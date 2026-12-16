"""The canary prober (CLAUDE.md section 4.6).

Sends safe requests (GET/HEAD unless ``probe.allow_unsafe_methods``) to each configured endpoint
and records a contract: the merged shape of up to ``max_pages`` pages, the status, where auth
worked, and how pagination works.

Secrets go only into outgoing requests. They never appear in results, contracts or log
records: exception text is redacted, and while probing a filter redacts httpx's own request log
lines (which include the full URL, query string and all).

Logging: failures that the contract records (auth_failed, http_error, non_json) log at INFO;
WARNING is kept for what only the log can tell (why a connection failed, why pagination
stopped early).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote, quote_plus

import httpx

from driftpilot import __version__
from driftpilot.config import ApiConfig, ConfigError, DriftConfig, EndpointConfig, ProbeSettings
from driftpilot.contract import AuthObservation, Contract, PaginationInfo, utc_timestamp
from driftpilot.shape import ROOT, Shape, child_key, infer_shape, merge_shapes

logger = logging.getLogger("driftpilot.probe")

SAFE_METHODS = frozenset({"GET", "HEAD"})
MAX_AUTH_ATTEMPTS = 6
REDACTED = "***"

_NO_PAGINATION = PaginationInfo(style="none")
_NO_BODY_STATUSES = frozenset({204, 205})
_PATH_PARAM_RE = re.compile(r"\{([^{}/]+)\}")
# Rule b: (top-level response key, request parameter), checked in this order.
_CURSOR_KEYS = (("next_cursor", "cursor"), ("next_page_token", "page_token"), ("cursor", "cursor"))
_LIBRARY_LOGGERS = ("httpx", "httpcore")


@dataclass
class ProbeResult:
    contract: Contract
    requests_made: int
    # e.g. ["query:api_key → 401", "header:Authorization(Bearer) → 200"]; never the secret.
    auth_attempts: list[str] = field(default_factory=list)


class _Placement(NamedTuple):
    placement: str  # "query" | "header"
    name: str
    scheme: str | None

    def label(self) -> str:
        scheme = f"({self.scheme})" if self.placement == "header" and self.scheme else ""
        return f"{self.placement}:{self.name}{scheme}"

    def key(self) -> tuple[str, str, str | None]:
        # Header names are case-insensitive; a scheme means nothing for a query parameter.
        if self.placement == "header":
            return ("header", self.name.lower(), self.scheme)
        return ("query", self.name, None)

    def observation(self) -> AuthObservation:
        scheme = self.scheme if self.placement == "header" else None
        return AuthObservation(placement=self.placement, name=self.name, scheme=scheme)


# --------------------------------------------------------------------------- public API


def make_client(api: ApiConfig) -> httpx.Client:
    """An httpx client for one API: base_url, timeout and a DriftPilot User-Agent."""
    return httpx.Client(
        base_url=api.base_url,
        timeout=api.timeout_s,
        headers={"User-Agent": f"driftpilot/{__version__}"},
        follow_redirects=False,
    )


def select_endpoints(
    cfg: DriftConfig, only_api: str | None = None, only_endpoint: str | None = None
) -> list[tuple[str, ApiConfig, EndpointConfig]]:
    """Configured endpoints matching the filters, in config order. Unknown names: ConfigError."""
    if only_api is not None and only_api not in cfg.apis:
        cfg.endpoint(only_api, only_endpoint or "")  # raises a ConfigError naming the API
    if only_api is not None and only_endpoint is not None:
        cfg.endpoint(only_api, only_endpoint)  # raises if this API lacks the endpoint
    selected = [
        (api_name, api, ep)
        for api_name, api in cfg.apis.items()
        if only_api is None or api_name == only_api
        for ep in api.endpoints
        if only_endpoint is None or ep.id == only_endpoint
    ]
    if only_endpoint is not None and not selected:
        raise ConfigError(f"apis: no endpoint with id {only_endpoint!r} in any API")
    return selected


def skip_reason(ep: EndpointConfig, settings: ProbeSettings) -> str | None:
    """Why the prober will not send requests to ``ep``, or None if it will."""
    if ep.kind == "webhook":
        return "webhook (its contract is built from sample files)"
    if not ep.probe:
        return "probe: false"
    if ep.method not in SAFE_METHODS and not settings.allow_unsafe_methods:
        return f"{ep.method} is not a safe method (set probe.allow_unsafe_methods to probe it)"
    return None


def probe_all(
    cfg: DriftConfig,
    *,
    only_api: str | None = None,
    only_endpoint: str | None = None,
    client_factory: Callable[[ApiConfig], httpx.Client] | None = None,
    sleep: Callable[[float], Any] = time.sleep,
) -> list[ProbeResult]:
    """Probe every selected, probe-able endpoint, one client per API, in config order."""
    plan: dict[str, list[EndpointConfig]] = {}
    for api_name, _api, ep in select_endpoints(cfg, only_api, only_endpoint):
        reason = skip_reason(ep, cfg.probe)
        if reason is not None:
            logger.info("skipping %s.%s: %s", api_name, ep.id, reason)
            continue
        _fill_path(api_name, ep)  # every config problem surfaces before the first request
        plan.setdefault(api_name, []).append(ep)

    # Looked up now, not at import: tests monkeypatch driftpilot.probe.make_client.
    factory = client_factory if client_factory is not None else make_client
    results: list[ProbeResult] = []
    for api_name, endpoints in plan.items():
        api = cfg.apis[api_name]
        try:
            client = factory(api)
        except httpx.InvalidURL:
            raise ConfigError(f"apis.{api_name}.base_url: not a valid URL") from None
        try:
            for ep in endpoints:
                result = probe_endpoint(api_name, api, ep, cfg.probe, client=client, sleep=sleep)
                results.append(result)
        finally:
            client.close()
    return results


def probe_endpoint(
    api_name: str,
    api: ApiConfig,
    ep: EndpointConfig,
    settings: ProbeSettings,
    *,
    client: httpx.Client,
    sleep: Callable[[float], Any] = time.sleep,
) -> ProbeResult:
    """Probe one endpoint. Network and HTTP failures become contract errors; never raises them."""
    secret = api.auth.value.get_secret_value() if api.auth.value is not None else ""
    with _redacted_library_logs({secret} if secret else set()):
        return _Probe(api_name, api, ep, settings, client, sleep, secret).run()


def snapshot_webhook(api_name: str, ep: EndpointConfig, settings: ProbeSettings) -> Contract:
    """A webhook's contract, built from its sample payload files."""
    where = f"apis.{api_name}.endpoints.{ep.id}.samples"
    if not ep.samples:
        raise ConfigError(f"{where}: a webhook needs at least one sample file")
    shapes = []
    for sample in ep.samples:
        try:
            document = json.loads(Path(sample).read_bytes())
        except OSError as exc:
            raise ConfigError(f"{where}: cannot read {sample} ({exc.strerror})") from None
        except ValueError as exc:
            raise ConfigError(f"{where}: {sample} is not valid JSON ({exc})") from None
        shapes.append(_infer(document, settings))
    return Contract(
        api=api_name,
        endpoint_id=ep.id,
        method=ep.method,
        path=None,
        status=200,  # a delivered payload; None would mean "unreachable" to the diff
        shape=merge_shapes(*shapes),
        auth=AuthObservation(placement="none"),
        pagination=_NO_PAGINATION,
        sample_count=len(shapes),
        observed_at=utc_timestamp(),
    )


# --------------------------------------------------------------------------- one probe


class _Probe:
    def __init__(
        self,
        api_name: str,
        api: ApiConfig,
        ep: EndpointConfig,
        settings: ProbeSettings,
        client: httpx.Client,
        sleep: Callable[[float], Any],
        secret: str,
    ) -> None:
        self.api_name, self.api, self.ep, self.settings = api_name, api, ep, settings
        self.client, self.sleep, self.secret = client, sleep, secret
        self.secrets = {secret} if secret else set()
        self.name = f"{api_name}.{ep.id}"
        self.path = _fill_path(api_name, ep)
        self.base_params: dict[str, Any] = dict(ep.params)
        self.requests_made = 0
        self.attempts: list[str] = []
        self.configured = (
            _Placement(api.auth.placement, api.auth.name, api.auth.scheme) if secret else None
        )

    # -- driving

    def run(self) -> ProbeResult:
        first = self._first_request()
        if isinstance(first, ProbeResult):
            return first
        response, placement = first
        auth = placement.observation() if placement else AuthObservation(placement="none")

        if self.ep.method == "HEAD" or response.status_code in _NO_BODY_STATUSES:
            # No body to describe: the contract records the status only.
            return self._result(response.status_code, auth, [Shape(samples=0, paths={})], 1)
        ok, body = _parse_json(response)
        if not ok:
            logger.info("%s: status %d but the body is not JSON", self.name, response.status_code)
            return self._failure(response.status_code, "non_json", auth)

        shapes = [_infer(body, self.settings)]
        pagination = _NO_PAGINATION
        if self.ep.pagination == "auto" and isinstance(body, dict):
            pagination = _detect_pagination(response, body, self.ep)
            if pagination.style != "none":
                shapes += self._more_pages(pagination, response, body, placement)
        return self._result(response.status_code, auth, shapes, len(shapes), pagination)

    def _first_request(self) -> tuple[httpx.Response, _Placement | None] | ProbeResult:
        """Send the first page, negotiating auth. Returns (response, placement) or a failure."""
        candidates: list[_Placement | None] = [self.configured]
        if self.configured is not None:
            seen = {self.configured.key()}
            for alternative in self.api.auth.alternatives:
                candidate = _Placement(alternative.placement, alternative.name, alternative.scheme)
                if candidate.key() not in seen:
                    seen.add(candidate.key())
                    candidates.append(candidate)
        configured_auth = (
            self.configured.observation() if self.configured else AuthObservation(placement="none")
        )

        first_status: int | None = None
        for index, placement in enumerate(candidates[:MAX_AUTH_ATTEMPTS]):
            try:
                response = self._send(self.path, self.base_params, placement)
            except (httpx.RequestError, httpx.InvalidURL) as exc:
                if placement is not None:
                    self.attempts.append(f"{placement.label()} → connection_error")
                logger.warning("%s: request failed (%s)", self.name, self._describe(exc))
                return self._failure(None, "connection_error", configured_auth)
            if placement is not None:
                self.attempts.append(f"{placement.label()} → {response.status_code}")
            if index == 0:
                first_status = response.status_code
            if response.is_success:
                if index > 0:
                    logger.info(
                        "%s: configured auth was rejected; %s worked",
                        self.name,
                        placement.label() if placement else "no auth",
                    )
                return response, placement
            if response.status_code not in (401, 403):
                if index == 0:
                    logger.info("%s: HTTP %d", self.name, response.status_code)
                    return self._failure(response.status_code, "http_error", configured_auth)
                continue  # an alternative failed differently: keep trying the others
            if placement is None:
                break  # no secret configured: nothing else to try
        logger.info(
            "%s: authentication failed (HTTP %s; %d attempt(s))",
            self.name,
            first_status,
            len(self.attempts) or 1,
        )
        return self._failure(first_status, "auth_failed", configured_auth)

    def _more_pages(
        self,
        pagination: PaginationInfo,
        response: httpx.Response,
        body: Any,
        placement: _Placement | None,
    ) -> list[Shape]:
        shapes: list[Shape] = []
        origin = _origin(response.url)
        state = _PageState.start(pagination, body, self.ep)
        previous: tuple[str, tuple] | None = None
        while 1 + len(shapes) < self.settings.max_pages:
            nxt = _next_page(pagination, response, body, state, self.base_params)
            if nxt is None:
                break
            url, params = nxt
            if url is None:
                url = self.path
            elif _origin(httpx.URL(url)) != origin:
                logger.warning("%s: next-page link points to another host; not followed", self.name)
                break
            signature = (url, tuple(sorted((k, str(v)) for k, v in params.items())))
            if signature == previous:
                break  # the provider sent us back to the same page
            previous = signature
            try:
                response = self._send(url, params, placement)
            except (httpx.RequestError, httpx.InvalidURL) as exc:
                logger.warning("%s: page %d failed (%s); stopping", self.name, 2 + len(shapes),
                               self._describe(exc))
                break
            if not response.is_success:
                logger.warning("%s: page %d returned HTTP %d; stopping", self.name,
                               2 + len(shapes), response.status_code)
                break
            ok, body = _parse_json(response)
            if not ok:
                logger.warning("%s: page %d is not JSON; stopping", self.name, 2 + len(shapes))
                break
            shapes.append(_infer(body, self.settings))
        return shapes

    # -- plumbing

    def _send(
        self, url: str, params: dict[str, Any], placement: _Placement | None
    ) -> httpx.Response:
        params = dict(params)
        headers = dict(self.ep.headers)
        if placement is not None:
            if placement.placement == "query":
                params[placement.name] = self.secret
            else:
                for existing in [h for h in headers if h.lower() == placement.name.lower()]:
                    del headers[existing]
                value = f"{placement.scheme} {self.secret}" if placement.scheme else self.secret
                headers[placement.name] = value
        # httpx's params= replaces a URL's own query string, so merge them here: a Link URL
        # ("?page=2") or a configured path ("/search?type=open") keeps its parameters, and
        # ours (pagination, auth) win on conflicts.
        target = httpx.URL(url)
        own = target.params.multi_items() if target.query else []
        merged = [(k, v) for k, v in own if k not in params] + list(params.items())
        if target.query:
            target = target.copy_with(query=None)
        if self.requests_made and self.settings.delay_s > 0:
            self.sleep(self.settings.delay_s)
        self.requests_made += 1
        return self.client.request(
            self.ep.method, target, params=merged or None, headers=headers
        )

    def _describe(self, exc: BaseException) -> str:
        text = str(exc)
        name = type(exc).__name__
        return f"{name}: {_redact(text, self.secrets)}" if text else name

    def _result(
        self,
        status: int,
        auth: AuthObservation,
        shapes: list[Shape],
        sample_count: int,
        pagination: PaginationInfo = _NO_PAGINATION,
    ) -> ProbeResult:
        contract = Contract(
            api=self.api_name,
            endpoint_id=self.ep.id,
            method=self.ep.method,
            path=self.ep.path,
            status=status,
            shape=merge_shapes(*shapes) if sample_count else Shape(samples=0, paths={}),
            auth=auth,
            pagination=pagination,
            sample_count=sample_count,
            observed_at=utc_timestamp(),
        )
        return ProbeResult(contract, self.requests_made, list(self.attempts))

    def _failure(self, status: int | None, error: str, auth: AuthObservation) -> ProbeResult:
        contract = Contract(
            api=self.api_name,
            endpoint_id=self.ep.id,
            method=self.ep.method,
            path=self.ep.path,
            status=status,
            error=error,
            shape=Shape(samples=0, paths={}),
            auth=auth,
            pagination=_NO_PAGINATION,
            sample_count=0,
            observed_at=utc_timestamp(),
        )
        return ProbeResult(contract, self.requests_made, list(self.attempts))


# --------------------------------------------------------------------------- pagination


@dataclass
class _PageState:
    page: int = 1
    offset: float = 0

    @classmethod
    def start(cls, pagination: PaginationInfo, body: Any, ep: EndpointConfig) -> _PageState:
        state = cls()
        if pagination.style == "page":
            state.page = _as_int(body.get("page")) or _as_int(ep.params.get("page")) or 1
        elif pagination.style == "offset":
            state.offset = body.get("offset", 0)
        return state


def _detect_pagination(response: httpx.Response, body: dict, ep: EndpointConfig) -> PaginationInfo:
    """The first matching rule (a-e) on the first page."""
    if response.links.get("next", {}).get("url"):
        return PaginationInfo(style="link", response_field="header:Link")
    for key, param in _CURSOR_KEYS:
        if key in body and (body[key] is None or isinstance(body[key], str)):
            return PaginationInfo(
                style="cursor", request_param=param, response_field=child_key(ROOT, key)
            )
    if isinstance(body.get("has_more"), bool) and ("page" in ep.params or "page" in body):
        return PaginationInfo(style="page", request_param="page", response_field="$.has_more")
    if _is_number(body.get("offset")) and (
        _is_number(body.get("limit")) or _is_number(body.get("total"))
    ):
        return PaginationInfo(style="offset", request_param="offset", response_field="$.offset")
    return _NO_PAGINATION


def _next_page(
    pagination: PaginationInfo,
    response: httpx.Response,
    body: Any,
    state: _PageState,
    base_params: dict[str, Any],
) -> tuple[str | None, dict[str, Any]] | None:
    """(url or None for the endpoint path, params) of the next page, or None at the end."""
    if pagination.style == "link":
        link = response.links.get("next", {}).get("url")
        return (str(response.url.join(link)), {}) if link else None
    if not isinstance(body, dict):
        return None
    if pagination.style == "cursor":
        key = pagination.response_field.removeprefix("$.") if pagination.response_field else ""
        value = body.get(key)
        if not isinstance(value, str) or not value:
            return None
        return None, {**base_params, pagination.request_param: value}
    if pagination.style == "page":
        if body.get("has_more") is not True:
            return None
        current = _as_int(body.get("page")) or state.page
        state.page = current + 1
        return None, {**base_params, "page": state.page}
    if pagination.style == "offset":
        items = next((value for value in body.values() if isinstance(value, list)), None)
        if not items:
            return None
        current = body.get("offset") if _is_number(body.get("offset")) else state.offset
        nxt = current + len(items)
        total = body.get("total")
        if _is_number(total) and nxt >= total:
            return None
        state.offset = nxt
        return None, {**base_params, "offset": int(nxt) if float(nxt).is_integer() else nxt}
    return None


# --------------------------------------------------------------------------- helpers


def _infer(document: Any, settings: ProbeSettings) -> Shape:
    return infer_shape(
        document,
        store_examples=settings.store_examples,
        max_array_items=settings.max_array_items,
    )


def _fill_path(api_name: str, ep: EndpointConfig) -> str:
    """The endpoint path with its URL-encoded path_params substituted."""
    path = ep.path or ""
    missing = [name for name in _PATH_PARAM_RE.findall(path) if name not in ep.path_params]
    if missing:
        names = ", ".join("{" + name + "}" for name in missing)
        raise ConfigError(f"apis.{api_name}.endpoints.{ep.id}.path_params: no value for {names}")
    return _PATH_PARAM_RE.sub(lambda m: quote(ep.path_params[m.group(1)], safe=""), path)


def _parse_json(response: httpx.Response) -> tuple[bool, Any]:
    try:
        return True, json.loads(response.content)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return False, None


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return (url.scheme, url.host, url.port)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _secret_variants(secret: str) -> set[str]:
    """The secret as it may appear in text: raw and in the URL encodings httpx and others use."""
    variants = {secret, quote(secret, safe=""), quote(secret), quote_plus(secret)}
    variants.add(str(httpx.QueryParams({"k": secret}))[2:])
    return {variant for variant in variants if variant}


def _redact(text: str, secrets: set[str]) -> str:
    variants = set().union(*(_secret_variants(s) for s in secrets if s)) if secrets else set()
    for variant in sorted(variants, key=len, reverse=True):
        text = text.replace(variant, REDACTED)
    return text


class _RedactingFilter(logging.Filter):
    """Rewrites log records whose message contains a secret (httpx logs full request URLs)."""

    def __init__(self, secrets: set[str]) -> None:
        super().__init__()
        self._secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a malformed record is not ours to fix
            return True
        cleaned = _redact(message, self._secrets)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return True


@contextmanager
def _redacted_library_logs(secrets: set[str]) -> Iterator[None]:
    if not secrets:
        yield
        return
    redactor = _RedactingFilter(secrets)
    loggers = [logging.getLogger(name) for name in _LIBRARY_LOGGERS]
    for library_logger in loggers:
        library_logger.addFilter(redactor)
    try:
        yield
    finally:
        for library_logger in loggers:
            library_logger.removeFilter(redactor)
