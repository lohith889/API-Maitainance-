"""driftpilot.yaml: pydantic models, ${ENV} interpolation and loading (CLAUDE.md section 4.3).

All models forbid unknown keys, so typos fail loudly. Validation errors are re-raised as
``ConfigError`` with one ``dotted.field: message`` line per problem and never echo input values,
because those may contain secrets.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

NAME_PATTERN = r"^[a-z][a-z0-9_]*$"
_HANDLER_RE = re.compile(r"^.+\.py:[A-Za-z_][A-Za-z0-9_]*$")
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

Name = Annotated[str, StringConstraints(pattern=NAME_PATTERN)]


class ConfigError(Exception):
    """A problem with driftpilot.yaml. The message names the dotted field, e.g. ``apis.x.auth``."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- auth


class AuthPlacement(_Model):
    placement: Literal["query", "header"]
    name: str
    scheme: str | None = None  # header only: sends f"{scheme} {secret}"


def _default_alternatives() -> list[AuthPlacement]:
    return [
        AuthPlacement(placement="header", name="Authorization", scheme="Bearer"),
        AuthPlacement(placement="header", name="X-API-Key"),
        AuthPlacement(placement="query", name="api_key"),
        AuthPlacement(placement="query", name="access_token"),
    ]


class AuthConfig(_Model):
    value: SecretStr | None = None  # None = unauthenticated
    placement: Literal["query", "header"] = "header"
    name: str = "Authorization"
    scheme: str | None = None
    # Tried in order, only after the configured placement gets a 401/403.
    alternatives: list[AuthPlacement] = Field(default_factory=_default_alternatives)


# --------------------------------------------------------------------------- endpoints & APIs


class EndpointConfig(_Model):
    id: Name  # unique within its API
    kind: Literal["http", "webhook"] = "http"
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    path: str | None = Field(default=None, validate_default=True)  # required for http
    path_params: dict[str, str] = {}
    params: dict[str, str | int | float | bool] = {}
    headers: dict[str, str] = {}
    pagination: Literal["auto", "none"] = "auto"
    probe: bool = True
    # Webhook only, at least one required; relative to the config dir (made absolute on load).
    samples: list[Path] = Field(default_factory=list, validate_default=True)
    handler: str | None = None  # webhook only: "relative/file.py:function"

    @field_validator("method", mode="before")
    @classmethod
    def _uppercase_method(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value

    @field_validator("path")
    @classmethod
    def _path_required_for_http(cls, value: str | None, info: ValidationInfo) -> str | None:
        if info.data.get("kind") == "http" and not value:
            raise ValueError("required for http endpoints")
        return value

    @field_validator("samples")
    @classmethod
    def _samples_for_webhooks_only(cls, value: list[Path], info: ValidationInfo) -> list[Path]:
        kind = info.data.get("kind")
        if kind == "webhook" and not value:
            raise ValueError("webhook endpoints need at least one sample file")
        if kind == "http" and value:
            raise ValueError("only valid for webhook endpoints")
        return value

    @field_validator("handler")
    @classmethod
    def _handler_for_webhooks_only(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return value
        if info.data.get("kind") != "webhook":
            raise ValueError("only valid for webhook endpoints")
        if not _HANDLER_RE.match(value):
            raise ValueError('must look like "relative/file.py:function"')
        return value


class ApiConfig(_Model):
    base_url: str
    timeout_s: float = Field(default=10.0, gt=0)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    endpoints: list[EndpointConfig]

    @field_validator("endpoints")
    @classmethod
    def _unique_endpoint_ids(cls, value: list[EndpointConfig]) -> list[EndpointConfig]:
        seen: set[str] = set()
        duplicates: list[str] = []
        for endpoint in value:
            if endpoint.id in seen and endpoint.id not in duplicates:
                duplicates.append(endpoint.id)
            seen.add(endpoint.id)
        if duplicates:
            raise ValueError(f"duplicate endpoint id(s): {', '.join(duplicates)}")
        return value


# --------------------------------------------------------------------------- settings


class ProbeSettings(_Model):
    max_pages: int = Field(default=3, ge=1)
    max_array_items: int = Field(default=50, ge=1)
    delay_s: float = Field(default=0.2, ge=0)
    allow_unsafe_methods: bool = False
    store_examples: bool = True


class CodeConfig(_Model):
    paths: list[Path]  # made absolute, relative to the config dir
    exclude: list[str] = []  # globs on posix-style paths relative to the config dir


class VerifyConfig(_Model):
    test_command: str | None = None  # "{python}" -> sys.executable (quoted if it has spaces)
    timeout_s: float = Field(default=600, gt=0)


DEFAULT_MODEL = "claude-opus-5-5"
GROQ_DEFAULT_MODEL = "openai/gpt-oss-120b"


class LLMConfig(_Model):
    provider: Literal["anthropic", "groq"] = "anthropic"
    model: str = DEFAULT_MODEL
    max_tokens: int = Field(default=16000, ge=1)
    # How many times ``fix --llm`` may try again, feeding the failed test output back to the
    # model, before everything is rolled back.
    attempts: int = Field(default=1, ge=1, le=5)

    @model_validator(mode="after")
    def _provider_default_model(self) -> LLMConfig:
        """A Groq config that names no model gets Groq's default, not a Claude model id."""
        if self.provider == "groq" and "model" not in self.model_fields_set:
            self.model = GROQ_DEFAULT_MODEL
        return self


class DriftConfig(_Model):
    version: Literal[1]
    state_dir: Path = Path(".driftpilot")  # made absolute, relative to the config dir
    apis: dict[Name, ApiConfig]  # key = API name
    probe: ProbeSettings = Field(default_factory=ProbeSettings)
    code: CodeConfig
    verify: VerifyConfig = Field(default_factory=VerifyConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    config_dir: Path  # set by load_config; YAML must not set it

    @model_validator(mode="after")
    def _make_paths_absolute(self) -> DriftConfig:
        base = Path(self.config_dir).resolve()
        self.config_dir = base
        self.state_dir = _absolute(base, self.state_dir)
        self.code.paths = [_absolute(base, p) for p in self.code.paths]
        for api in self.apis.values():
            for endpoint in api.endpoints:
                endpoint.samples = [_absolute(base, p) for p in endpoint.samples]
        return self

    def secret_values(self) -> set[str]:
        """Every non-empty auth value (used by redaction)."""
        secrets: set[str] = set()
        for api in self.apis.values():
            if api.auth.value is not None:
                secret = api.auth.value.get_secret_value()
                if secret:
                    secrets.add(secret)
        return secrets

    def resolved_test_command(self) -> str | None:
        """The verify command with ``{python}`` replaced by the running interpreter."""
        command = self.verify.test_command
        if command is None:
            return None
        python = sys.executable
        if " " in python:
            python = f'"{python}"'
        return command.replace("{python}", python)

    def endpoint(self, api: str, endpoint_id: str) -> EndpointConfig:
        api_config = self.apis.get(api)
        if api_config is None:
            known = ", ".join(sorted(self.apis)) or "none"
            raise ConfigError(f"apis.{api}: no API with this name (configured: {known})")
        for endpoint in api_config.endpoints:
            if endpoint.id == endpoint_id:
                return endpoint
        known = ", ".join(ep.id for ep in api_config.endpoints) or "none"
        raise ConfigError(
            f"apis.{api}.endpoints: no endpoint with id {endpoint_id!r} (configured: {known})"
        )


def _absolute(base: Path, path: Path) -> Path:
    return (base / path).resolve()


# --------------------------------------------------------------------------- loading


def interpolate_env(obj: Any, environ: Mapping[str, str] = os.environ, *, _path: str = "") -> Any:
    """Replace ``${VAR}`` and ``${VAR:-default}`` in every string inside ``obj``.

    Returns a new structure; the input is not mutated. ``${VAR:-default}`` uses the default when
    VAR is unset or empty. A ``${VAR}`` without a default whose VAR is unset raises ConfigError.
    Substituted values are not scanned again.
    """
    if isinstance(obj, str):

        def _substitute(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            value = environ.get(name)
            if default is not None:
                return value if value else default
            if value is None:
                where = f"{_path}: " if _path else ""
                raise ConfigError(
                    f"{where}environment variable {name} is not set "
                    f"(set it, or write ${{{name}:-default}})"
                )
            return value

        return _ENV_RE.sub(_substitute, obj)
    if isinstance(obj, dict):
        return {
            key: interpolate_env(value, environ, _path=_join(_path, key))
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [
            interpolate_env(value, environ, _path=_join(_path, index))
            for index, value in enumerate(obj)
        ]
    return obj


def load_config(path: str | Path) -> DriftConfig:
    """Read, interpolate and validate a driftpilot.yaml file."""
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"{config_path}: config file not found") from None
    except OSError as exc:
        raise ConfigError(f"{config_path}: cannot read config file ({exc.strerror})") from None

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{config_path}: invalid YAML: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{config_path}: the top level must be a mapping")
    if "config_dir" in raw:
        raise ConfigError("config_dir: must not be set in the config file; it is set automatically")

    raw = interpolate_env(raw)
    raw["config_dir"] = config_path.resolve().parent
    try:
        return DriftConfig.model_validate(raw)
    except ValidationError as exc:
        # Not chained: the pydantic error carries the raw input values, which may hold secrets.
        raise ConfigError(_format_validation_error(config_path, exc)) from None


def _join(prefix: str, part: object) -> str:
    return f"{prefix}.{part}" if prefix else str(part)


def _format_validation_error(config_path: Path, exc: ValidationError) -> str:
    lines = [f"invalid config {config_path}:"]
    for error in exc.errors(include_url=False, include_input=False, include_context=False):
        location = ".".join(str(part) for part in error["loc"]) or "(top level)"
        message = error["msg"].removeprefix("Value error, ")
        lines.append(f"  {location}: {message}")
    return "\n".join(lines)
