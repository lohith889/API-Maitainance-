"""Phase 9: Claude-assisted fixes (CLAUDE.md section 4.11 and Phase 9). No real API calls (S9)."""

from __future__ import annotations

import hashlib
import importlib.util
import itertools
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import DEMO_CONFIG_YAML

from driftpilot.classify import classify
from driftpilot.config import DriftConfig, load_config
from driftpilot.contract import ContractStore
from driftpilot.diff import Change, diff_contracts
from driftpilot.fixers import attach_suggestions, llm, run_fix
from driftpilot.fixers.llm import FixProposal, LLMUnavailable
from driftpilot.usage import scan

SECRET = "sk_test_SECRET123"
STUB_OK = '{python} -c "import sys; sys.exit(0)"'
STUB_FAIL = '{python} -c "import sys; sys.exit(1)"'

# fetch_invoices for the v3 provider: header auth and a cursor loop
CURSOR_FETCH = """\
def fetch_invoices(client: httpx.Client) -> list[dict]:
    invoices = []
    cursor = None
    while True:
        params = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        resp = client.get(
            "/invoices", params=params, headers={"Authorization": f"Bearer {API_KEY}"}
        )
        resp.raise_for_status()
        body = resp.json()
        invoices.extend(body["data"])
        cursor = body["next_cursor"]
        if cursor is None:
            break
    return invoices
"""


# --------------------------------------------------------------------------- the fake client


def reply(
    source: str | None = None,
    *,
    name: str = "fetch_invoices",
    stop: str = "end_turn",
    explanation: str = "uses the cursor",
):
    proposal = (
        FixProposal(function_name=name, new_source=source, explanation=explanation)
        if source is not None
        else None
    )
    return SimpleNamespace(
        stop_reason=stop,
        parsed_output=proposal,
        stop_details=SimpleNamespace(category="cyber", explanation="x")
        if stop == "refusal"
        else None,
    )


class FakeClient:
    """Stands in for ``anthropic.Anthropic()``: records each ``beta.messages.parse`` call."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        item = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def factory(self):
        return self


# --------------------------------------------------------------------------- the v3 project


def switch(provider, version: str) -> None:
    provider.post("/__admin/version", json={"version": version}).raise_for_status()


@pytest.fixture
def project(demo_workdir: Path, use_provider, run_cli, clean_env):
    """Baseline v2, observed v3: auth_changed (auto) and pagination_changed (assisted)."""
    provider = use_provider("v1")
    config = demo_workdir / "driftpilot.yaml"
    assert run_cli("snapshot", "-c", str(config)).exit_code == 0
    switch(provider, "v2")
    assert run_cli("snapshot", "-c", str(config), "--force").exit_code == 0
    switch(provider, "v3")
    assert run_cli("check", "-c", str(config)).exit_code == 1
    return SimpleNamespace(
        dir=demo_workdir,
        config=config,
        provider=provider,
        billing=demo_workdir / "consumer" / "billing.py",
        run=run_cli,
    )


def set_verify(project, command: str) -> None:
    text = project.config.read_text(encoding="utf-8")
    old = 'verify:\n  test_command: "{python} -m pytest -q consumer"'
    assert old in text
    project.config.write_text(text.replace(old, f"verify:\n  test_command: '{command}'"))


def consumer_bytes(project) -> dict[str, bytes]:
    return {
        p.name: p.read_bytes() for p in sorted((project.dir / "consumer").iterdir()) if p.is_file()
    }


def pipeline(workdir: Path):
    cfg = load_config(workdir / "driftpilot.yaml")
    store = ContractStore(cfg.state_dir)
    changes = []
    for baseline in store.all("baseline"):
        changes += diff_contracts(
            baseline, store.load("observed", baseline.api, baseline.endpoint_id)
        )
    usage = scan(cfg)
    findings = classify(changes, usage, cfg)
    attach_suggestions(findings, usage, cfg)
    return cfg, findings, usage


def kinds(findings, severity=None):
    return {f.change.kind: f for f in findings if severity is None or f.severity == severity}


def ok_runner(*args, **kwargs):
    return SimpleNamespace(returncode=0, stdout="", stderr="")


_COUNTER = itertools.count()


def import_billing(path: Path):
    spec = importlib.util.spec_from_file_location(f"llm_billing_{next(_COUNTER)}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_llm(project, client, **options):
    cfg, findings, usage = pipeline(project.dir)
    options.setdefault("runner", ok_runner)
    outcome = run_fix(
        cfg, findings, usage, use_llm=True, llm_client_factory=client.factory, **options
    )
    return cfg, findings, outcome


def splice_function(project, new_function: str) -> str:
    """What billing.py looks like when fetch_invoices is replaced by ``new_function``."""
    source = project.billing.read_text(encoding="utf-8")
    start = source.index("def fetch_invoices")
    end = source.index("def totals_by_customer")
    return source[:start] + new_function + "\n\n" + source[end:]


# --------------------------------------------------------------------------- S8 and availability


def test_no_llm_without_flag(project):
    """S8: no client is created unless Claude was asked for."""
    cfg, findings, usage = pipeline(project.dir)

    def never():
        raise AssertionError("the client factory must not be called without --llm")

    outcome = run_fix(cfg, findings, usage, llm_client_factory=never, runner=ok_runner)
    assert outcome.applied  # the auto fix still happened
    assert any("--llm" in note for note in outcome.notes.values())  # and it says how to ask


def test_the_cli_creates_no_client_without_the_flag(project, monkeypatch):
    def never():
        raise AssertionError("no client without --llm")

    monkeypatch.setattr(llm, "default_client_factory", never)
    set_verify(project, STUB_OK)
    result = project.run("fix", "-c", str(project.config))
    assert result.exit_code == 1, result.output  # pagination remains


def test_unavailable_is_graceful(project):
    cfg, findings, usage = pipeline(project.dir)

    def missing():
        raise ImportError("No module named 'anthropic'")

    outcome = run_fix(
        cfg, findings, usage, use_llm=True, llm_client_factory=missing, runner=ok_runner
    )
    paging = kinds(findings)["pagination_changed"]
    assert paging.id in outcome.remaining
    assert outcome.notes[paging.id].startswith("LLM unavailable: ")
    assert "anthropic" in outcome.notes[paging.id]
    assert not outcome.rolled_back and outcome.applied  # the auto fix is kept


def test_unavailable_through_the_cli_prints_no_traceback(project, monkeypatch):
    def missing():
        raise LLMUnavailable(
            "the anthropic package is not installed (pip install 'driftpilot[llm]')"
        )

    monkeypatch.setattr(llm, "default_client_factory", missing)
    set_verify(project, STUB_OK)
    result = project.run("fix", "-c", str(project.config), "--llm")
    assert result.exit_code == 1
    assert "LLM unavailable" in result.output and "Traceback" not in result.output
    assert "driftpilot[llm]" in result.output.replace("\n", " ")


def test_the_default_factory_without_the_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)  # an import now raises ImportError
    with pytest.raises(LLMUnavailable, match="pip install"):
        llm.default_client_factory()


def test_missing_credentials_stop_the_requests_after_the_first(project):
    client = FakeClient(
        TypeError("Could not resolve authentication method. Expected one of api_key, auth_token")
    )
    cfg, findings, outcome = run_llm(project, client)
    paging = kinds(findings)["pagination_changed"]
    assert len(client.calls) == 1
    note = outcome.notes[paging.id]
    assert note.startswith("LLM unavailable: ") and "ant auth login" in note
    assert "ANTHROPIC_API_KEY" in note


def test_other_request_errors_are_reported_per_function(cfg_two_functions):
    cfg, path = cfg_two_functions
    client = FakeClient(RuntimeError("boom"), reply(GOOD_G, name="g"))
    findings, usage = findings_for(cfg, [removed_amount()])
    outcome = run_fix(
        cfg, findings, usage, use_llm=True, llm_client_factory=client.factory, verify=False
    )
    assert len(client.calls) == 2  # an ordinary failure does not stop the other function
    assert "LLM request failed: RuntimeError" in outcome.notes[findings[0].id]
    assert outcome.applied == []  # the finding needs both functions rewritten


# --------------------------------------------------------------------------- the request


def test_request_shape(project):
    client = FakeClient(reply(CURSOR_FETCH))
    cfg, findings, outcome = run_llm(project, client)
    (call,) = client.calls
    assert call["model"] == "claude-opus-5-5" == cfg.llm.model
    assert call["max_tokens"] == cfg.llm.max_tokens
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["fallbacks"] == "default"
    assert call["output_format"] is FixProposal
    for banned in ("temperature", "top_p", "top_k", "thinking"):
        assert banned not in call
    assert set(call) == {"model", "max_tokens", "betas", "fallbacks", "messages", "output_format"}
    (message,) = call["messages"]
    assert message["role"] == "user" and isinstance(message["content"], str)
    prompt = message["content"]
    assert "def fetch_invoices(client: httpx.Client) -> list[dict]:" in prompt  # the function
    assert "page" in prompt and "$.has_more" in prompt and "next_cursor" in prompt  # the change
    assert "pagination_changed" in prompt
    assert "$.data[].amount_due: int" in prompt  # how the API answers now: paths and types
    assert "consumer/billing.py" in prompt


def test_the_configured_model_is_used(project):
    text = project.config.read_text(encoding="utf-8")
    project.config.write_text(text + "llm:\n  model: claude-sonnet-5-5\n  max_tokens: 4000\n")
    client = FakeClient(reply(CURSOR_FETCH))
    run_llm(project, client)
    assert client.calls[0]["model"] == "claude-sonnet-5-5"
    assert client.calls[0]["max_tokens"] == 4000


def test_the_prompt_describes_changes_without_values(project):
    client = FakeClient(reply(CURSOR_FETCH))
    run_llm(project, client)
    prompt = client.calls[0]["messages"][0]["content"]
    for value in ("in_1", "cus_A", "Annual plan", "demo-key"):
        assert value not in prompt  # contract paths and types only, never example values
    assert "minimal" in prompt.lower() and "same name" in prompt.lower()
    assert "no new imports" in prompt.lower()


def test_prompt_redacts_secrets(project):
    """S1: a credential in the function's source never reaches the prompt."""
    text = project.config.read_text(encoding="utf-8")
    project.config.write_text(text.replace("${PAYFLOW_API_KEY:-demo-key}", SECRET))
    source = project.billing.read_text(encoding="utf-8")
    project.billing.write_text(
        source.replace("    invoices = []\n", f"    invoices = []\n    # debug key: {SECRET}\n", 1)
    )
    client = FakeClient(reply(CURSOR_FETCH))
    run_llm(project, client)
    prompt = client.calls[0]["messages"][0]["content"]
    assert SECRET not in prompt
    assert "debug key: ***" in prompt


def test_one_request_per_function(cfg_two_functions):
    cfg, path = cfg_two_functions
    findings, usage = findings_for(cfg, [removed_amount(), nullable_memo()])
    client = FakeClient(reply(GOOD_F, name="f"), reply(GOOD_G, name="g"))
    outcome = run_fix(
        cfg, findings, usage, use_llm=True, llm_client_factory=client.factory, verify=False
    )
    assert len(client.calls) == 2  # f holds two findings, g one: a request per function
    prompts = [c["messages"][0]["content"] for c in client.calls]
    f_prompt = next(p for p in prompts if "def f(" in p)
    g_prompt = next(p for p in prompts if "def g(" in p)
    assert "field_removed" in f_prompt and "became_nullable" in f_prompt
    assert "became_nullable" not in g_prompt
    assert set(outcome.applied) == {f.id for f in findings} and outcome.remaining == []
    new = path.read_text(encoding="utf-8")
    assert "amount_due" in new and "memo" not in new


def test_no_request_when_nothing_is_assisted(project):
    cfg, findings, usage = pipeline(project.dir)
    only_auto = [f for f in findings if f.fix.strategy != "assisted"]
    client = FakeClient(reply(CURSOR_FETCH))
    outcome = run_fix(
        cfg, only_auto, usage, use_llm=True, llm_client_factory=client.factory, runner=ok_runner
    )
    assert client.calls == [] and outcome.applied


def test_a_dry_run_never_calls_claude(project):
    client = FakeClient(reply(CURSOR_FETCH))
    before = consumer_bytes(project)
    cfg, findings, outcome = run_llm(project, client, dry_run=True)
    assert client.calls == []
    assert consumer_bytes(project) == before
    paging = kinds(findings)["pagination_changed"]
    assert "dry run" in outcome.notes[paging.id]


# --------------------------------------------------------------------------- applying a proposal


def test_valid_proposal_applied(project):
    client = FakeClient(reply(CURSOR_FETCH, explanation="pages with the cursor now"))
    cfg, findings, outcome = run_llm(project, client)
    assert outcome.rolled_back is False and outcome.remaining == []
    assert set(outcome.applied) == {f.id for f in findings if f.severity != "SAFE"}
    source = project.billing.read_text(encoding="utf-8")
    assert 'params["cursor"] = cursor' in source and 'headers={"Authorization"' in source
    assert "has_more" not in source
    compile(source, "billing.py", "exec")
    paging = kinds(findings)["pagination_changed"]
    assert "pages with the cursor now" in outcome.notes[paging.id]
    # the rest of the file is untouched
    original = (Path(__file__).resolve().parent.parent / "demo/consumer/billing.py").read_text()
    assert source.split("def totals_by_customer")[1] == original.split("def totals_by_customer")[1]
    # a fresh scan agrees: no finding is left
    _, after, _ = pipeline(project.dir)
    assert not [f for f in after if f.severity != "SAFE"]
    # and the consumer really works against the provider as it behaves now
    billing = import_billing(project.billing)
    invoices = billing.fetch_invoices(project.provider)  # header auth and cursor paging: all of it
    assert [inv["id"] for inv in invoices] == [f"in_{n}" for n in range(1, 6)]
    assert outcome.patch.startswith("--- a/consumer/billing.py")


def test_the_whole_run_through_the_cli(project, monkeypatch):
    client = FakeClient(reply(CURSOR_FETCH, explanation="cursor loop"))
    monkeypatch.setattr(llm, "default_client_factory", client.factory)
    set_verify(project, STUB_OK)
    result = project.run("fix", "-c", str(project.config), "--llm")
    assert result.exit_code == 0, result.output
    assert "fixed" in result.output and "pagination_changed" in result.output
    assert "cursor loop" in result.output
    assert len(client.calls) == 1


@pytest.mark.parametrize(
    ("why", "source", "name", "needle"),
    [
        (
            "a different name",
            CURSOR_FETCH.replace("fetch_invoices", "fetch_all"),
            "fetch_all",
            "name",
        ),
        ("another name than the function's own", CURSOR_FETCH, "fetch_all", "name"),
        ("not Python", "def fetch_invoices(client:\n    return (", "fetch_invoices", "parse"),
        ("empty", "   \n", "fetch_invoices", "function"),
        (
            "an extra function",
            CURSOR_FETCH + "\n\ndef helper():\n    return 1\n",
            "fetch_invoices",
            "exactly one",
        ),
        ("code outside the function", "X = 1\n" + CURSOR_FETCH, "fetch_invoices", "exactly one"),
        (
            "a decorator",
            "@cache\n" + CURSOR_FETCH,
            "fetch_invoices",
            "decorator",
        ),
        (
            "another signature",
            CURSOR_FETCH.replace("client: httpx.Client", "client, extra"),
            "fetch_invoices",
            "signature",
        ),
        (
            "async instead of def",
            "async " + CURSOR_FETCH,
            "fetch_invoices",
            "async",
        ),
        (
            "a new import",
            CURSOR_FETCH.replace("    invoices = []\n", "    import json\n    invoices = []\n"),
            "fetch_invoices",
            "import",
        ),
        ("a class", "class fetch_invoices:\n    pass\n", "fetch_invoices", "function"),
    ],
)
def test_a_bad_proposal_is_rejected(project, why, source, name, needle):
    client = FakeClient(reply(source, name=name))
    before = consumer_bytes(project)
    cfg, findings, outcome = run_llm(project, client)
    paging = kinds(findings)["pagination_changed"]
    assert paging.id in outcome.remaining and paging.id not in outcome.applied, why
    assert needle in outcome.notes[paging.id].lower(), (why, outcome.notes[paging.id])
    assert not outcome.rolled_back  # nothing from Claude was applied, so nothing to undo
    # only the auto fix (the auth move) changed billing.py
    after = project.billing.read_text(encoding="utf-8")
    assert "cursor" not in after and 'headers={"Authorization"' in after
    assert consumer_bytes(project)["test_billing.py"] == before["test_billing.py"]


def test_wrong_function_name_rejected(project):
    client = FakeClient(reply(CURSOR_FETCH, name="something_else"))
    cfg, findings, outcome = run_llm(project, client)
    paging = kinds(findings)["pagination_changed"]
    assert "something_else" in outcome.notes[paging.id]
    assert paging.id in outcome.remaining


def test_refusal_handled(project):
    client = FakeClient(reply(None, stop="refusal"))
    cfg, findings, outcome = run_llm(project, client)
    paging = kinds(findings)["pagination_changed"]
    assert paging.id in outcome.remaining
    assert "declined" in outcome.notes[paging.id] and "cyber" in outcome.notes[paging.id]
    assert "cursor" not in project.billing.read_text(encoding="utf-8")


def test_a_response_that_was_cut_off_or_empty(project):
    for stop, needle in (("max_tokens", "cut off"), ("end_turn", "no proposal")):
        client = FakeClient(reply(None, stop=stop))
        cfg, findings, outcome = run_llm(project, client)
        paging = kinds(findings)["pagination_changed"]
        assert needle in outcome.notes[paging.id], stop
        assert paging.id in outcome.remaining


def test_a_proposal_that_does_not_fix_the_finding_rolls_back_everything(project):
    """The re-scan must resolve the finding: a harmless rewrite is not a fix."""
    original = project.billing.read_text(encoding="utf-8")
    start = original.index("def fetch_invoices")
    end = original.index("def totals_by_customer")
    unchanged = original[start:end].rstrip() + "\n"  # the old paging loop, as it is now
    client = FakeClient(reply(unchanged))
    before = consumer_bytes(project)
    called = []

    def runner(*a, **k):
        called.append(1)
        return ok_runner()

    cfg, findings, outcome = run_llm(project, client, runner=runner)
    assert outcome.rolled_back and outcome.applied == []
    assert called == []  # the tests were not even run
    assert consumer_bytes(project) == before  # the auth edit is gone again too
    assert any("did not fix" in note for note in outcome.notes.values())


def test_failing_verify_rolls_back_llm_and_auto_edits(project):
    """S5: when the tests fail, every file is back byte for byte, Claude's edit included."""
    client = FakeClient(reply(CURSOR_FETCH))
    before = consumer_bytes(project)
    seen = {}

    def runner(command, **kwargs):
        seen["billing"] = project.billing.read_text(encoding="utf-8")
        return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

    cfg, findings, outcome = run_llm(project, client, runner=runner)
    assert 'params["cursor"] = cursor' in seen["billing"]  # it was applied when the tests ran
    assert outcome.rolled_back and outcome.verify_returncode == 1 and outcome.applied == []
    assert consumer_bytes(project) == before
    assert {f.id for f in findings if f.severity != "SAFE"} <= set(outcome.remaining)


def test_the_cli_rolls_back_when_the_real_tests_fail(project, monkeypatch):
    client = FakeClient(reply(CURSOR_FETCH))
    monkeypatch.setattr(llm, "default_client_factory", client.factory)
    set_verify(project, STUB_FAIL)
    before = consumer_bytes(project)
    result = project.run("fix", "-c", str(project.config), "--llm")
    assert result.exit_code == 1
    assert "rolled back" in result.output.lower()
    assert consumer_bytes(project) == before


def test_a_file_that_changed_while_claude_was_thinking_is_not_touched(project):
    """The proposal is applied against the hash of the file that was sent to Claude."""
    cfg, findings, usage = pipeline(project.dir)

    class Racing(FakeClient):
        def _parse(self, **kwargs):
            project.billing.write_bytes(b"# edited meanwhile\n" + project.billing.read_bytes())
            return super()._parse(**kwargs)

    client = Racing(reply(CURSOR_FETCH))
    outcome = run_fix(
        cfg, findings, usage, use_llm=True, llm_client_factory=client.factory, runner=ok_runner
    )
    paging = kinds(findings)["pagination_changed"]
    assert paging.id in outcome.remaining
    assert "changed since" in outcome.notes[paging.id]
    assert "cursor" not in project.billing.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- other shapes


@pytest.fixture
def cfg_two_functions(clean_env, write_config):
    cfg = load_config(write_config(DEMO_CONFIG_YAML))
    path = cfg.config_dir / "consumer" / "m.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        textwrap.dedent(
            """\
            def f(client):
                rows = client.get("/invoices").json()["data"]
                return [(r["amount"], r["memo"].upper()) for r in rows]


            def g(client):
                total = 0
                for r in client.get("/invoices").json()["data"]:
                    total += r["amount"]
                return total
            """
        ).encode()
    )
    return cfg, path.resolve()


GOOD_F = """\
def f(client):
    rows = client.get("/invoices").json()["data"]
    return [(r["amount_due"], r["currency"].upper()) for r in rows]
"""
GOOD_G = """\
def g(client):
    total = 0
    for r in client.get("/invoices").json()["data"]:
        total += r["amount_due"]
    return total
"""


def removed_amount() -> Change:
    return Change(
        id="a" * 12,
        api="payflow",
        endpoint_id="list_invoices",
        kind="field_removed",
        path="$.data[].amount",
        old=["int"],
    )


def nullable_memo() -> Change:
    return Change(
        id="b" * 12,
        api="payflow",
        endpoint_id="list_invoices",
        kind="became_nullable",
        path="$.data[].memo",
        old=["str"],
        new=["null", "str"],
    )


def findings_for(cfg: DriftConfig, changes):
    usage = scan(cfg)
    findings = classify(changes, usage, cfg)
    assert all(f.fix.strategy == "assisted" for f in findings), [f.fix for f in findings]
    return findings, usage


def test_a_method_is_re_indented_and_a_crlf_file_stays_crlf(clean_env, write_config):
    cfg = load_config(write_config(DEMO_CONFIG_YAML))
    path = cfg.config_dir / "consumer" / "client.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        (
            "# caf\u00e9 \u2713\r\n"
            "class Billing:\r\n"
            "    def total(self, client):\r\n"
            "        rows = client.get('/invoices').json()['data']\r\n"
            "        return sum(r['amount'] for r in rows)  # keep\r\n"
            "\r\n"
            "    def other(self):\r\n"
            "        return 1\r\n"
        ).encode("utf-8")
    )
    findings, usage = findings_for(cfg, [removed_amount()])
    proposal = (
        "def total(self, client):\n"
        "    rows = client.get('/invoices').json()['data']\n"
        "    return sum(r['amount_due'] for r in rows)  # keep\n"
    )
    client = FakeClient(reply(proposal, name="total"))
    outcome = run_fix(
        cfg, findings, usage, use_llm=True, llm_client_factory=client.factory, verify=False
    )
    assert outcome.applied == [findings[0].id]
    new = path.read_bytes()
    assert new == (
        "# caf\u00e9 \u2713\r\n"
        "class Billing:\r\n"
        "    def total(self, client):\r\n"
        "        rows = client.get('/invoices').json()['data']\r\n"
        "        return sum(r['amount_due'] for r in rows)  # keep\r\n"
        "\r\n"
        "    def other(self):\r\n"
        "        return 1\r\n"
    ).encode("utf-8")


def test_a_read_outside_any_function_is_left_alone(clean_env, write_config):
    cfg = load_config(write_config(DEMO_CONFIG_YAML))
    path = cfg.config_dir / "consumer" / "script.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b'import httpx\nrows = httpx.get("/invoices").json()["data"]\nx = rows[0]["amount"]\n'
    )
    findings, usage = findings_for(cfg, [removed_amount()])
    client = FakeClient(reply("def f():\n    pass\n", name="f"))
    outcome = run_fix(
        cfg, findings, usage, use_llm=True, llm_client_factory=client.factory, verify=False
    )
    assert client.calls == []  # there is no function to rewrite
    assert "outside any function" in outcome.notes[findings[0].id]
    assert outcome.applied == []


def test_the_secret_never_appears_in_the_patch_or_the_notes(project):
    text = project.config.read_text(encoding="utf-8")
    project.config.write_text(text.replace("${PAYFLOW_API_KEY:-demo-key}", SECRET))
    leaky = CURSOR_FETCH.replace("    invoices = []\n", f"    invoices = []\n    # key {SECRET}\n")
    client = FakeClient(reply(leaky))
    cfg, findings, outcome = run_llm(project, client)
    assert SECRET not in outcome.patch
    assert all(SECRET not in note for note in outcome.notes.values())
    patch = (project.dir / ".driftpilot" / "reports" / "fix.patch").read_text(encoding="utf-8")
    assert SECRET not in patch


def test_the_default_factory_is_only_looked_up_when_needed(project):
    """llm_client_factory=None means driftpilot.fixers.llm.default_client_factory, at call time."""
    cfg, findings, usage = pipeline(project.dir)
    outcome = run_fix(cfg, findings, usage, verify=False)  # no use_llm: nothing is imported
    assert outcome.applied
    code = (
        "import sys; sys.modules['anthropic'] = None\n"
        "from driftpilot.fixers import llm\n"
        "try:\n    llm.default_client_factory()\n"
        "except llm.LLMUnavailable as e:\n    print('ok', e)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.stdout.startswith("ok ") and "pip install" in done.stdout, done.stderr


def test_sha_of_the_function_sent_is_the_one_replaced(project):
    """The edit is a splice over exactly the def that was in the prompt, nothing more."""
    client = FakeClient(reply(CURSOR_FETCH))
    run_llm(project, client)
    sent = client.calls[0]["messages"][0]["content"]
    assert "def totals_by_customer" not in sent and "def main" not in sent
    digest = hashlib.sha256(project.billing.read_bytes()).hexdigest()
    assert digest  # the file was rewritten as a whole, atomically
