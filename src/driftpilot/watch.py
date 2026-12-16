"""Runtime drift watching (CLAUDE.md section 4.12).

``instrument(client, config=...)`` adds a response hook to an ``httpx`` client. For each response
that belongs to a configured endpoint it infers the body's shape, diffs it against the baseline,
and appends one line to ``events.jsonl`` the first time a given set of changes is seen. An event
holds only paths, type names and change kinds: never a body, a query string, a header or a value
(S1, S3). ``driftpilot check --events`` later merges those events into the report.

The watcher fails open (S4): any error inside the hook is swallowed and logged at debug level, and
the response is never altered. The hook only reads the body, which httpx allows inside a hook and
which leaves ``response.json()`` working for the caller.

``observe(payload, ...)`` runs the same pipeline for a ``kind: webhook`` endpoint.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from driftpilot.classify import Finding, classify
from driftpilot.config import DriftConfig, EndpointConfig, load_config
from driftpilot.contract import Contract, ContractStore, utc_timestamp
from driftpilot.diff import Change, diff_contracts
from driftpilot.shape import infer_shape
from driftpilot.usage import UsageIndex

logger = logging.getLogger("driftpilot.watch")

# One response is a noisy witness: fields it lacks may be optional, and it may hold more than the
# baseline saw. Only what a single response can show reliably is reported.
REPORTED = frozenset(
    {"field_removed", "field_renamed", "type_changed", "became_nullable", "status_changed"}
)
_ALWAYS_PRESENT = 0.99  # a baseline field must have been in at least this share of its objects
# An outage or a rate limit says nothing about how the API behaves, and a logged event would be
# re-reported by every `check --events` until the file is cleared.
_TRANSIENT_STATUSES = frozenset({408, 425, 429})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_PARAM = re.compile(r"\{[^{}]*\}")


# --------------------------------------------------------------------------- public API


def instrument(
    client: httpx.Client,
    *,
    config: str | Path | DriftConfig,
    api: str | None = None,
    sample_rate: float = 1.0,
    events_path: Path | None = None,
) -> httpx.Client:
    """Add the drift hook to ``client``. If setup fails, ``client`` is returned untouched."""
    watcher = _setup(config, api, sample_rate, events_path)
    if watcher is None:
        return client
    try:
        client.event_hooks["response"].append(watcher.sync_hook)
    except Exception as exc:
        logger.warning("driftpilot: runtime watcher disabled: cannot add the hook (%s)", _name(exc))
    return client


def instrument_async(
    client: httpx.AsyncClient,
    *,
    config: str | Path | DriftConfig,
    api: str | None = None,
    sample_rate: float = 1.0,
    events_path: Path | None = None,
) -> httpx.AsyncClient:
    """The same for an ``httpx.AsyncClient``; the hook is a coroutine."""
    watcher = _setup(config, api, sample_rate, events_path)
    if watcher is None:
        return client
    try:
        client.event_hooks["response"].append(watcher.async_hook)
    except Exception as exc:
        logger.warning("driftpilot: runtime watcher disabled: cannot add the hook (%s)", _name(exc))
    return client


def observe(
    payload: Any,
    *,
    config: str | Path | DriftConfig,
    api: str,
    endpoint: str,
    events_path: Path | None = None,
) -> list[Change]:
    """Check an inbound webhook payload against the webhook's baseline.

    Returns the drift found (also logged to ``events.jsonl`` the first time), or ``[]`` for a
    payload that matches, an unknown or non-webhook endpoint, or any failure. Never raises.

    ``payload`` is the decoded JSON, or the raw request body (``bytes`` or ``str``) as a web
    framework hands it over; a body that is not valid JSON gives ``[]``.
    """
    try:
        payload = _decode(payload)
        cfg = _load(config)
        if cfg.endpoint(api, endpoint).kind != "webhook":
            return []
        baseline = ContractStore(cfg.state_dir).load("baseline", api, endpoint)
        if baseline is None:
            return []
        changes = _drift(baseline, payload, baseline.status or 200, cfg)
    except Exception as exc:
        logger.debug("driftpilot: observe failed (%s)", _name(exc))
        return []
    if changes:
        try:
            path = events_path if events_path is not None else cfg.state_dir / "events.jsonl"
            _Log(Path(path)).record(baseline, None, baseline.status or 200, changes)
        except Exception as exc:  # the drift is still returned to the caller
            logger.debug("driftpilot: could not log the event (%s)", _name(exc))
    return changes


def _decode(payload: Any) -> Any:
    if isinstance(payload, (bytes, bytearray, str)):
        return json.loads(payload)  # ValueError for a body that is not JSON: observe() returns []
    return payload


def read_events(path: Path) -> list[dict]:
    """The events in a JSON Lines file. Missing files and damaged lines are skipped."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    events: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def runtime_findings(
    cfg: DriftConfig,
    events_path: Path,
    usage: UsageIndex,
    baselines: dict[tuple[str, str], Contract],
    exclude_ids: set[str],
) -> list[Finding]:
    """Classify the changes recorded in ``events_path`` as findings with ``source="runtime"``.

    A change is left out if the probe already reported it (``exclude_ids``: the probe finding
    wins), if it is repeated, or if it no longer matches the current baseline: after ``accept`` an
    old event describes drift the baseline has absorbed.
    """
    changes: dict[str, Change] = {}
    for event in read_events(events_path):
        raw_changes = event.get("changes")
        if not isinstance(raw_changes, list):
            continue
        for raw in raw_changes:
            try:
                change = Change.model_validate(raw)
            except ValidationError:
                continue
            baseline = baselines.get((change.api, change.endpoint_id))
            if change.id in exclude_ids or change.id in changes or baseline is None:
                continue
            if _still_applies(change, baseline):
                changes[change.id] = change
    return classify(list(changes.values()), usage, cfg, source="runtime")


# --------------------------------------------------------------------------- setup


def _setup(
    config: str | Path | DriftConfig,
    api: str | None,
    sample_rate: float,
    events_path: Path | None,
) -> _Watcher | None:
    try:
        cfg = _load(config)
        store = ContractStore(cfg.state_dir)
        baselines = {(c.api, c.endpoint_id): c for c in store.all("baseline")}
        routes = _routes(cfg, baselines, api)
        path = Path(events_path) if events_path is not None else cfg.state_dir / "events.jsonl"
        return _Watcher(cfg, routes, api is None, sample_rate, _Log(path))
    except Exception as exc:
        logger.warning("driftpilot: runtime watcher disabled: %s", _describe(exc))
        return None


def _load(config: str | Path | DriftConfig) -> DriftConfig:
    return config if isinstance(config, DriftConfig) else load_config(config)


def _name(exc: BaseException) -> str:
    return type(exc).__name__


def _describe(exc: BaseException) -> str:
    # Our own errors name files and fields, never values; anything else is just a type name.
    return str(exc) if type(exc).__module__.startswith("driftpilot") else _name(exc)


# --------------------------------------------------------------------------- matching


@dataclass(frozen=True)
class _Route:
    api: str
    endpoint: EndpointConfig
    baseline: Contract
    scheme: str
    host: str
    port: int | None
    prefix: str  # the path part of base_url, without a trailing slash
    pattern: re.Pattern[str]
    literal: int  # characters outside {params}: the more, the more specific the template

    def matches_host(self, url: httpx.URL) -> bool:
        port = url.port or _DEFAULT_PORTS.get(url.scheme)
        return url.host.lower() == self.host and port == self.port


def _routes(
    cfg: DriftConfig, baselines: dict[tuple[str, str], Contract], only_api: str | None
) -> list[_Route]:
    if only_api is not None and only_api not in cfg.apis:
        raise ValueError(f"apis.{only_api}: no such API in the config")
    routes = []
    for api_name, api in cfg.apis.items():
        if only_api is not None and api_name != only_api:
            continue
        base = urlsplit(api.base_url)
        port = base.port or _DEFAULT_PORTS.get(base.scheme)
        for ep in api.endpoints:
            baseline = baselines.get((api_name, ep.id))
            if ep.kind != "http" or not ep.path or baseline is None:
                continue
            template = _normal(ep.path.split("?", 1)[0])
            parts = _PARAM.split(template)
            pattern = re.compile("[^/]+".join(re.escape(part) for part in parts))
            routes.append(
                _Route(
                    api=api_name,
                    endpoint=ep,
                    baseline=baseline,
                    scheme=base.scheme,
                    host=(base.hostname or "").lower(),
                    port=port,
                    prefix=base.path.rstrip("/"),
                    pattern=pattern,
                    literal=sum(len(part) for part in parts),
                )
            )
    return routes


def _normal(path: str) -> str:
    return path.rstrip("/") or "/"


# --------------------------------------------------------------------------- the watcher


class _Watcher:
    def __init__(
        self, cfg: DriftConfig, routes: list[_Route], match_host: bool, rate: float, log: _Log
    ) -> None:
        self.cfg = cfg
        self.routes = routes
        self.match_host = match_host
        self.rate = rate
        self.log = log

    def sync_hook(self, response: httpx.Response) -> None:
        try:
            response.read()  # httpx requires this before the body is touched inside a hook
            self.handle(response)
        except Exception as exc:  # S4: never raise into the application
            logger.debug("driftpilot: watcher error (%s)", _name(exc))

    async def async_hook(self, response: httpx.Response) -> None:
        try:
            await response.aread()
            self.handle(response)
        except Exception as exc:  # S4
            logger.debug("driftpilot: watcher error (%s)", _name(exc))

    def handle(self, response: httpx.Response) -> None:
        if random.random() >= self.rate:
            return
        route = self._route(response.request)
        if route is None:
            return
        try:
            document = json.loads(response.content)
        except ValueError:
            return
        changes = _drift(route.baseline, document, response.status_code, self.cfg)
        if changes:
            self.log.record(route.baseline, route.endpoint.path, response.status_code, changes)

    def _route(self, request: httpx.Request) -> _Route | None:
        method, url = request.method.upper(), request.url
        path = _normal(url.path)
        best: _Route | None = None
        for route in self.routes:
            if route.endpoint.method != method:
                continue
            if self.match_host and not route.matches_host(url):
                continue
            relative = path
            if route.prefix:
                if path != route.prefix and not path.startswith(route.prefix + "/"):
                    continue
                relative = _normal(path[len(route.prefix) :])
            if route.pattern.fullmatch(relative) and (best is None or route.literal > best.literal):
                best = route
        return best


# --------------------------------------------------------------------------- the comparison


def _drift(baseline: Contract, document: Any, status: int, cfg: DriftConfig) -> list[Change]:
    """The reportable differences between one response (or payload) and its baseline."""
    observed = Contract(
        api=baseline.api,
        endpoint_id=baseline.endpoint_id,
        method=baseline.method,
        path=baseline.path,
        status=status,
        shape=infer_shape(
            document,
            store_examples=cfg.probe.store_examples,
            max_array_items=cfg.probe.max_array_items,
        ),
        auth=baseline.auth,  # probes judge auth and pagination, not single responses
        pagination=baseline.pagination,
        sample_count=1,
        observed_at=utc_timestamp(),
    )
    changes = diff_contracts(baseline, observed)
    if status >= 500 or status in _TRANSIENT_STATUSES:
        return []
    if not 200 <= status < 300:
        return [c for c in changes if c.kind == "status_changed"]  # an error body is not the shape
    kept = []
    for change in changes:
        if change.kind not in REPORTED:
            continue
        if change.kind in ("field_removed", "field_renamed") and change.path is not None:
            if baseline.shape.presence(change.path) < _ALWAYS_PRESENT:
                continue  # an optional field may simply be absent from this response
        kept.append(change)
    return kept


def _still_applies(change: Change, baseline: Contract) -> bool:
    """Does ``change`` still describe a difference from the current baseline?"""
    if change.kind == "status_changed":
        return change.old == baseline.status
    info = baseline.shape.paths.get(change.path) if change.path is not None else None
    if info is None:
        return False  # the baseline no longer has the field (it was accepted, or never had it)
    if change.kind == "field_removed":
        return True
    if change.kind == "field_renamed":
        return change.new_path not in baseline.shape.paths
    if change.kind == "type_changed":
        return change.old == sorted(info.types - {"null"})
    if change.kind == "became_nullable":
        return "null" not in info.types
    return False


# --------------------------------------------------------------------------- the event log


class _Log:
    """Appends one JSON line per new set of changes; remembers which it has seen."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.seen = {
            event["fingerprint"]
            for event in read_events(path)
            if isinstance(event.get("fingerprint"), str)
        }

    def record(
        self,
        baseline: Contract,
        path_template: str | None,
        status: int,
        changes: list[Change],
    ) -> None:
        fingerprint = hashlib.sha1("|".join(sorted(c.id for c in changes)).encode()).hexdigest()[
            :12
        ]
        with self.lock:
            if fingerprint in self.seen:
                return
            event = {
                "ts": utc_timestamp(),
                "api": baseline.api,
                "endpoint_id": baseline.endpoint_id,
                "method": baseline.method,
                "path_template": path_template,  # the template, never the concrete path
                "status": status,
                "fingerprint": fingerprint,
                "changes": [c.model_dump(mode="json") for c in changes],
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(event, sort_keys=True) + "\n")
            self.seen.add(fingerprint)
