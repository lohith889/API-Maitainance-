"""Per-endpoint contracts and their on-disk store (CLAUDE.md section 4.5).

Layout under the state dir::

    baseline/<api>/<endpoint_id>.json          committed
    history/<stamp>/<api>/<endpoint_id>.json   committed
    observed/<api>/<endpoint_id>.json          last probe (gitignored)

Files are ``json.dumps(..., sort_keys=True, indent=2, ensure_ascii=False) + "\\n"`` in UTF-8 with
``\\n`` newlines on every OS, so equal contracts give byte-identical files.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from driftpilot.config import NAME_PATTERN
from driftpilot.shape import Shape

SCHEMA_VERSION = 1
Kind = Literal["baseline", "observed"]
_KINDS: tuple[str, ...] = ("baseline", "observed")
_NAME_RE = re.compile(NAME_PATTERN)


class ContractError(Exception):
    """A contract file is unreadable, invalid, of an unknown schema version, or misplaced."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuthObservation(_Model):
    placement: Literal["none", "query", "header"]
    name: str | None = None
    scheme: str | None = None


class PaginationInfo(_Model):
    style: Literal["none", "page", "offset", "cursor", "link"]
    request_param: str | None = None  # "page", "cursor", "offset", "page_token"
    response_field: str | None = None  # a field path ("$.has_more") or "header:Link"


class Contract(_Model):
    schema_version: Literal[1] = 1
    api: str
    endpoint_id: str
    method: str
    path: str | None  # None for webhooks
    status: int | None  # None = unreachable
    error: Literal["auth_failed", "connection_error", "http_error", "non_json"] | None = None
    shape: Shape
    auth: AuthObservation
    pagination: PaginationInfo
    sample_count: int  # pages fetched, or webhook samples
    observed_at: str  # ISO-8601 UTC, e.g. "2026-12-16T09:30:00Z"


def utc_timestamp(now: datetime | None = None) -> str:
    """ISO-8601 UTC with second precision, e.g. ``2026-12-16T09:30:00Z``. Naive = UTC."""
    return _as_utc(now).strftime("%Y-%m-%dT%H:%M:%SZ")


def contract_bytes(contract: Contract) -> bytes:
    """The exact bytes a contract is stored as."""
    text = json.dumps(
        contract.model_dump(mode="json"), sort_keys=True, indent=2, ensure_ascii=False
    )
    return (text + "\n").encode("utf-8")


class ContractStore:
    """Reads and writes contracts under ``state_dir``."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)

    def path_for(self, kind: Kind, api: str, endpoint_id: str) -> Path:
        if kind not in _KINDS:
            raise ValueError(f"kind must be 'baseline' or 'observed', not {kind!r}")
        _check_name("api", api)
        _check_name("endpoint_id", endpoint_id)
        return self.state_dir / kind / api / f"{endpoint_id}.json"

    def save(self, kind: Kind, contract: Contract) -> Path:
        path = self.path_for(kind, contract.api, contract.endpoint_id)
        _write_atomic(path, contract_bytes(contract))
        return path

    def load(self, kind: Kind, api: str, endpoint_id: str) -> Contract | None:
        path = self.path_for(kind, api, endpoint_id)
        if not path.is_file():
            return None
        return _read_contract(path, api, endpoint_id)

    def all(self, kind: Kind) -> list[Contract]:
        """Every contract of this kind, sorted by (api, endpoint_id)."""
        return [_read_contract(path, api, ep) for api, ep, path in self._files(kind)]

    def accept(
        self,
        api: str | None = None,
        endpoint_id: str | None = None,
        *,
        now: datetime | None = None,
    ) -> list[Path]:
        """Promote matching observed contracts to baselines, archiving replaced baselines.

        Everything is checked before anything moves: each observed file must load, and no
        history entry may be overwritten. Returns the destination paths, in the order moved.
        """
        stamp = _as_utc(now).strftime("%Y%m%dT%H%M%SZ")
        moves: list[tuple[Path, Path]] = []
        for file_api, file_endpoint, observed_path in self._files("observed"):
            if api is not None and file_api != api:
                continue
            if endpoint_id is not None and file_endpoint != endpoint_id:
                continue
            _read_contract(observed_path, file_api, file_endpoint)  # must be valid
            baseline_path = self.path_for("baseline", file_api, file_endpoint)
            if baseline_path.exists():
                history_path = self.state_dir / "history" / stamp / file_api / baseline_path.name
                if history_path.exists():
                    raise ContractError(
                        f"{history_path}: history entry already exists; accept again later"
                    )
                moves.append((baseline_path, history_path))
            moves.append((observed_path, baseline_path))

        moved: list[Path] = []
        for source, destination in moves:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, destination)
            moved.append(destination)
        return moved

    def _files(self, kind: Kind) -> Iterator[tuple[str, str, Path]]:
        """(api, endpoint_id, path) for each well-named contract file, sorted."""
        base = self.state_dir / kind
        if not base.is_dir():
            return
        entries = []
        for path in base.glob("*/*.json"):
            api, endpoint_id = path.parent.name, path.stem
            if path.is_file() and _NAME_RE.fullmatch(api) and _NAME_RE.fullmatch(endpoint_id):
                entries.append((api, endpoint_id, path))
        yield from sorted(entries)


def _check_name(field: str, value: str) -> None:
    # Names become path components: never let one escape the state dir.
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ContractError(f"invalid {field} {value!r}: must match {NAME_PATTERN}")


def _as_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _read_contract(path: Path, api: str, endpoint_id: str) -> Contract:
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError(f"{path}: unreadable contract ({exc})") from None
    if not isinstance(data, dict):
        raise ContractError(f"{path}: a contract must be a JSON object")
    version = data.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ContractError(
            f"{path}: unsupported schema_version {version!r} (this DriftPilot reads "
            f"{SCHEMA_VERSION})"
        )
    try:
        contract = Contract.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
            for err in exc.errors(include_url=False, include_input=False)
        )
        raise ContractError(f"{path}: invalid contract: {problems}") from None
    if (contract.api, contract.endpoint_id) != (api, endpoint_id):
        raise ContractError(
            f"{path}: holds the contract for {contract.api}/{contract.endpoint_id}, "
            f"expected {api}/{endpoint_id}"
        )
    return contract


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
