"""Groq as the model behind ``fix --llm`` (``llm.provider: groq``).

Groq serves open models through an OpenAI-compatible chat API. ``GroqClient`` wraps it in the
small interface the rest of the LLM stage already uses, ``client.beta.messages.parse(...)``, so
prompt building, validation, the re-scan, the tests and the rollback are exactly the same as for
Claude. Only the transport differs.

- The key comes from ``GROQ_API_KEY`` (never from the config file, never printed or logged). The
  endpoint can be moved with ``GROQ_BASE_URL``.
- It talks plain HTTPS through ``httpx``, which DriftPilot already depends on.
- Answers are requested as strict JSON matching the proposal schema, falling back to
  ``json_object`` for a model that does not support schemas.
- Rate limits and 5xx answers are retried after the advised pause; everything else raises a
  ``GroqError`` whose message never contains the key.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from driftpilot.credentials import groq_key
from driftpilot.fixers.llm import LLMUnavailable

DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
ENV_KEY = "GROQ_API_KEY"
ENV_BASE_URL = "GROQ_BASE_URL"
MAX_ERROR_TEXT = 200
MAX_PAUSE_S = 30.0


class GroqError(Exception):
    """A request to Groq failed. The message never contains the API key."""


class AuthenticationError(GroqError):
    """Groq rejected the key. The name matters: ``llm`` treats it as "no usable credentials"."""


class GroqClient:
    """``client.beta.messages.parse(...)`` on top of Groq's chat completions endpoint."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], Any] = time.sleep,
        max_retries: int = 3,
        timeout_s: float = 180.0,
    ) -> None:
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._transport = transport
        self._sleep = sleep
        self._max_retries = max_retries
        self._timeout_s = timeout_s
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def __repr__(self) -> str:
        return f"GroqClient(base_url={self.base_url!r})"

    # ------------------------------------------------------------------ the parse() interface

    def _parse(self, **kwargs: Any) -> SimpleNamespace:
        """One chat completion, returned the way ``anthropic``'s ``parse`` helper returns it.

        ``betas`` and ``fallbacks`` (Claude-only arguments) are accepted and ignored.
        """
        output_format: type[BaseModel] | None = kwargs.get("output_format")
        messages = [{"role": "system", "content": _system_prompt(output_format)}]
        messages += list(kwargs["messages"])
        body: dict[str, Any] = {
            "model": kwargs["model"],
            "messages": messages,
            "max_tokens": kwargs.get("max_tokens"),
        }
        if output_format is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": output_format.__name__,
                    "schema": _strict_schema(output_format.model_json_schema()),
                    "strict": True,
                },
            }
        response = self._post(body)
        if response.status_code == 400 and output_format is not None and _mentions_format(response):
            body["response_format"] = {"type": "json_object"}  # this model has no schema mode
            response = self._post(body)
        if response.status_code != 200:
            detail = self._error_text(response)
            raise GroqError(f"Groq answered HTTP {response.status_code}: {detail}")

        try:
            choice = response.json()["choices"][0]
            content = (choice.get("message") or {}).get("content")
            finish = choice.get("finish_reason")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise GroqError("Groq sent an answer in an unexpected shape") from None
        cut_off = finish == "length"
        proposal = None
        if not cut_off and output_format is not None:
            proposal = _parse_proposal(content, output_format)
        return SimpleNamespace(
            stop_reason="max_tokens" if cut_off else "end_turn",
            parsed_output=proposal,
            stop_details=None,
        )

    # ------------------------------------------------------------------ transport

    def _post(self, body: dict[str, Any]) -> httpx.Response:
        url = f"{self.base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        attempt = 0
        while True:
            try:
                with httpx.Client(transport=self._transport, timeout=self._timeout_s) as http:
                    response = http.post(url, headers=headers, json=body)
            except httpx.HTTPError as exc:
                # The exception text can hold the URL; the type name says enough.
                if attempt >= self._max_retries:
                    raise GroqError(f"cannot reach Groq ({type(exc).__name__})") from None
                self._sleep(_backoff(attempt))
                attempt += 1
                continue
            if response.status_code in (401, 403):
                raise AuthenticationError(
                    f"Groq rejected the API key (HTTP {response.status_code}); "
                    f"check ${ENV_KEY} at console.groq.com"
                )
            if response.status_code == 429 or response.status_code >= 500:
                if attempt >= self._max_retries:
                    raise GroqError(
                        f"Groq answered HTTP {response.status_code} after {attempt + 1} attempts: "
                        f"{self._error_text(response)}"
                    )
                self._sleep(_pause(response, attempt))
                attempt += 1
                continue
            return response

    def _error_text(self, response: httpx.Response) -> str:
        try:
            error = response.json().get("error")
            text = error.get("message") if isinstance(error, dict) else str(error)
        except (ValueError, AttributeError):
            text = response.text
        text = " ".join(str(text or "").split())[:MAX_ERROR_TEXT]
        return text.replace(self._api_key, "***") if self._api_key else text


def groq_client_factory() -> GroqClient:
    """A client from ``GROQ_API_KEY`` (and ``GROQ_BASE_URL``, if set)."""
    key = groq_key(Path.cwd())
    if not key:
        raise LLMUnavailable(
            f"{ENV_KEY} is not set (create a key at console.groq.com and export it)"
        )
    return GroqClient(key, base_url=os.environ.get(ENV_BASE_URL) or DEFAULT_BASE_URL)


# --------------------------------------------------------------------------- helpers


def _system_prompt(output_format: type[BaseModel] | None) -> str:
    if output_format is None:
        return "You are a careful senior Python engineer."
    fields = ", ".join(output_format.model_fields)
    return (
        "You are a careful senior Python engineer. Answer with one JSON object and nothing else "
        f"(no prose, no code fences) with exactly these string fields: {fields}."
    )


def _strict_schema(schema: Any) -> Any:
    """Pydantic's schema, without titles, with ``additionalProperties: false`` (strict mode)."""
    if isinstance(schema, list):
        return [_strict_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "title" and isinstance(value, str):
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: _strict_schema(sub) for name, sub in value.items()}
        else:
            out[key] = _strict_schema(value)
    if out.get("type") == "object":
        out["additionalProperties"] = False
    return out


def _mentions_format(response: httpx.Response) -> bool:
    text = response.text.lower()
    return "response_format" in text or "json_schema" in text


def _parse_proposal(content: Any, output_format: type[BaseModel]) -> BaseModel | None:
    """The model's answer as ``output_format``, or None if it is not usable."""
    if not isinstance(content, str) or not content.strip():
        return None
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    candidates = [text.strip()]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            return output_format.model_validate_json(candidate)
        except (ValidationError, json.JSONDecodeError, ValueError):
            continue
    return None


def _backoff(attempt: int) -> float:
    return float(min(2**attempt, 8))


def _pause(response: httpx.Response, attempt: int) -> float:
    """The server's ``retry-after`` (capped), else an exponential backoff."""
    try:
        return min(float(response.headers["retry-after"]), MAX_PAUSE_S)
    except (KeyError, ValueError):
        return _backoff(attempt)
