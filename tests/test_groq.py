"""The Groq backend for ``fix --llm`` (config, request shape, errors). No real calls (S9)."""

from __future__ import annotations

import json

import httpx
import pytest

from driftpilot.config import ConfigError, load_config
from driftpilot.fixers import groq, llm
from driftpilot.fixers.llm import FixProposal, LLMUnavailable

KEY = "gsk_TEST_KEY_0123456789"
BASE = "https://groq.test/openai/v1"
PROPOSAL = {"function_name": "f", "new_source": "def f():\n    return 1", "explanation": "ok"}

CONFIG = """\
version: 1
apis:
  a:
    base_url: http://x.test
    endpoints:
      - {id: e, path: /e}
code: {paths: [src]}
"""


def completion(content, finish="stop"):
    return httpx.Response(
        200,
        json={
            "choices": [
                {"finish_reason": finish, "message": {"role": "assistant", "content": content}}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )


def make_client(handler, **options):
    options.setdefault("sleep", lambda _s: None)
    return groq.GroqClient(
        KEY, base_url=BASE, transport=httpx.MockTransport(handler), **options
    )


def ask(client, **overrides):
    kwargs = {
        "model": "openai/gpt-oss-120b",
        "max_tokens": 1000,
        "betas": ["ignored-by-groq"],
        "fallbacks": "default",
        "messages": [{"role": "user", "content": "rewrite f"}],
        "output_format": FixProposal,
    }
    kwargs.update(overrides)
    return client.beta.messages.parse(**kwargs)


# --------------------------------------------------------------------------- config


def test_groq_provider_picks_its_own_default_model(write_config):
    path = write_config(CONFIG + "llm:\n  provider: groq\n")
    cfg = load_config(path)
    assert cfg.llm.provider == "groq"
    assert cfg.llm.model == "openai/gpt-oss-120b"


def test_an_explicit_model_is_kept(write_config):
    path = write_config(CONFIG + "llm:\n  provider: groq\n  model: qwen/qwen3.8-27b\n")
    assert load_config(path).llm.model == "qwen/qwen3.8-27b"


def test_the_default_provider_is_unchanged(write_config):
    cfg = load_config(write_config(CONFIG))
    llm = cfg.llm
    assert (llm.provider, llm.model, llm.attempts) == ("anthropic", "claude-opus-5-5", 1)


@pytest.mark.parametrize("text", ["provider: openai", "attempts: 0", "attempts: 9"])
def test_invalid_llm_settings_are_rejected(write_config, text):
    with pytest.raises(ConfigError, match=r"llm\."):
        load_config(write_config(CONFIG + f"llm:\n  {text}\n"))


# --------------------------------------------------------------------------- the request


def test_request_shape():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return completion(json.dumps(PROPOSAL))

    response = ask(make_client(handler))
    assert seen["url"] == f"{BASE}/chat/completions"
    assert seen["auth"] == f"Bearer {KEY}"
    body = seen["body"]
    assert body["model"] == "openai/gpt-oss-120b"
    assert body["max_tokens"] == 1000
    assert not {"temperature", "top_p", "betas", "fallbacks"} & body.keys()
    assert body["messages"][0]["role"] == "system"
    assert "JSON" in body["messages"][0]["content"]
    assert body["messages"][-1] == {"role": "user", "content": "rewrite f"}
    schema = body["response_format"]
    assert schema["type"] == "json_schema"
    assert schema["json_schema"]["name"] == "FixProposal"
    assert set(schema["json_schema"]["schema"]["properties"]) == {
        "function_name",
        "new_source",
        "explanation",
    }
    assert response.stop_reason == "end_turn"
    assert response.parsed_output == FixProposal(**PROPOSAL)


def test_fenced_json_is_accepted():
    client = make_client(lambda r: completion("```json\n" + json.dumps(PROPOSAL) + "\n```"))
    assert ask(client).parsed_output == FixProposal(**PROPOSAL)


def test_a_cut_off_answer_says_max_tokens():
    response = ask(make_client(lambda r: completion('{"function_na', finish="length")))
    assert response.stop_reason == "max_tokens"
    assert response.parsed_output is None


@pytest.mark.parametrize("content", ["not json at all", '{"function_name": "f"}', "", None])
def test_an_unusable_answer_gives_no_proposal(content):
    response = ask(make_client(lambda r: completion(content)))
    assert response.parsed_output is None
    assert response.stop_reason == "end_turn"


def test_a_model_without_json_schema_falls_back_to_json_object():
    formats = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        formats.append(body["response_format"]["type"])
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(
                400, json={"error": {"message": "response_format json_schema is not supported"}}
            )
        return completion(json.dumps(PROPOSAL))

    response = ask(make_client(handler))
    assert formats == ["json_schema", "json_object"]
    assert response.parsed_output == FixProposal(**PROPOSAL)


# --------------------------------------------------------------------------- failures


def test_a_rejected_key_means_unavailable_and_never_leaks_the_key():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"Invalid API Key {KEY}"}})

    with pytest.raises(Exception) as caught:
        ask(make_client(handler))
    assert type(caught.value).__name__ == "AuthenticationError"
    assert KEY not in str(caught.value)
    assert llm._unavailable_reason(caught.value) is not None


def test_rate_limits_are_retried_after_the_advised_pause():
    calls, sleeps = [], []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 3:
            slow = {"error": {"message": "slow"}}
            return httpx.Response(429, headers={"retry-after": "2"}, json=slow)
        return completion(json.dumps(PROPOSAL))

    response = ask(make_client(handler, sleep=sleeps.append))
    assert len(calls) == 3
    assert sleeps == [2.0, 2.0]
    assert response.parsed_output is not None


def test_giving_up_after_the_retries_raises_a_named_error():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, json={"error": {"message": "overloaded"}})

    with pytest.raises(Exception) as caught:
        ask(make_client(handler, max_retries=2))
    assert len(calls) == 3
    assert type(caught.value).__name__ == "GroqError"
    assert "503" in str(caught.value)


def test_a_network_failure_is_a_groq_error_without_the_key():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url} with {KEY}")

    with pytest.raises(Exception) as caught:
        ask(make_client(handler, max_retries=0))
    assert type(caught.value).__name__ == "GroqError"
    assert KEY not in str(caught.value)


def test_the_key_is_not_in_the_clients_repr():
    assert KEY not in repr(make_client(lambda r: completion("{}")))


# --------------------------------------------------------------------------- the factory


def test_the_factory_needs_a_key(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(LLMUnavailable, match="GROQ_API_KEY"):
        groq.groq_client_factory()


def test_the_factory_reads_the_key_and_base_url_from_the_environment(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    monkeypatch.setenv("GROQ_BASE_URL", BASE)
    client = groq.groq_client_factory()
    assert isinstance(client, groq.GroqClient)
    assert client.base_url == BASE


def test_the_provider_chooses_the_factory(write_config, monkeypatch):
    sentinel = object()
    monkeypatch.setattr(llm, "default_client_factory", lambda: sentinel)
    anthropic_cfg = load_config(write_config(CONFIG))
    assert llm.factory_for(anthropic_cfg)() is sentinel  # looked up at call time

    groq_cfg = load_config(write_config(CONFIG + "llm:\n  provider: groq\n", name="g.yaml"))
    assert llm.factory_for(groq_cfg) is groq.groq_client_factory


def test_notes_name_the_model_that_did_the_work(write_config):
    anthropic_cfg = load_config(write_config(CONFIG))
    groq_cfg = load_config(write_config(CONFIG + "llm:\n  provider: groq\n", name="g.yaml"))
    assert llm.who(anthropic_cfg) == "Claude"
    assert llm.who(groq_cfg) == "openai/gpt-oss-120b"


def test_local_key(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    (tmp_path / ".env").write_text(f'GROQ_API_KEY="{KEY}"', encoding="utf-8-sig")
    assert groq.groq_client_factory()._api_key == KEY
    monkeypatch.setenv("GROQ_API_KEY", "override")
    assert groq.groq_client_factory()._api_key == "override"
