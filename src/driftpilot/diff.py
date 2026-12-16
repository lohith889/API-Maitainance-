"""Contract diffing (CLAUDE.md section 4.7).

``diff_contracts(old, new)`` compares two contracts of one endpoint and returns the ``Change``
list, sorted and deterministic. A ``Change`` carries only field paths, type names, statuses,
auth placements and pagination dicts: never example values or hashes (S3).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from difflib import SequenceMatcher
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict

from driftpilot.contract import Contract
from driftpilot.shape import ROOT, Shape, TypeInfo, last_segment, parent_path

ChangeKind = Literal[
    "field_added",
    "field_removed",
    "field_renamed",
    "type_changed",
    "became_nullable",
    "presence_dropped",
    "status_changed",
    "auth_changed",
    "pagination_changed",
    "endpoint_unreachable",
]

_KIND_ORDER = {kind: index for index, kind in enumerate(get_args(ChangeKind))}

RENAME_MIN_CONFIDENCE = 0.4  # below this a removed/added pair stays two changes
AUTO_FIX_CONFIDENCE = 0.7  # classify auto-fixes renames at or above this
_PRESENT = 0.99  # "always present" for presence checks
_FOLDED_TOP_LEVEL_KEYS = (
    "page",
    "has_more",
    "next_cursor",
    "next_page_token",
    "cursor",
    "offset",
    "next",
)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    api: str
    endpoint_id: str
    kind: ChangeKind
    path: str | None = None  # field path (the old path, for renames)
    new_path: str | None = None  # renames only
    old: Any = None  # sorted type list / status / auth dict / pagination dict
    new: Any = None
    confidence: float = 1.0  # renames: heuristic score
    details: dict[str, Any] = {}  # e.g. {"folded": [...]}, {"type_change": {...}}


def diff_contracts(old: Contract, new: Contract) -> list[Change]:
    """The changes between a baseline (``old``) and an observation (``new``) of one endpoint."""
    if (old.api, old.endpoint_id) != (new.api, new.endpoint_id):
        raise ValueError(
            f"cannot diff {old.api}/{old.endpoint_id} against {new.api}/{new.endpoint_id}"
        )
    make = _Maker(new.api, new.endpoint_id)

    # 1. An unreachable endpoint says nothing about fields: report it and stop.
    if new.status is None or new.error is not None:
        return [
            make(
                "endpoint_unreachable",
                old=old.status,
                new={"status": new.status, "error": new.error},
            )
        ]

    changes: list[Change] = []
    # 2. status
    if old.status is not None and new.status is not None and old.status != new.status:
        changes.append(make("status_changed", old=old.status, new=new.status))
    # 3. auth
    old_auth, new_auth = old.auth.model_dump(mode="json"), new.auth.model_dump(mode="json")
    if old_auth != new_auth:
        changes.append(make("auth_changed", old=old_auth, new=new_auth))
    # 4. pagination
    pagination: Change | None = None
    old_page = old.pagination.model_dump(mode="json")
    new_page = new.pagination.model_dump(mode="json")
    if old_page != new_page:
        pagination = make("pagination_changed", old=old_page, new=new_page)

    # 5 and 6. fields
    field_changes = _diff_fields(old.shape, new.shape, make)

    # 7. pagination folding: one provider change, one finding
    if pagination is not None:
        fold_paths = {f"$.{key}" for key in _FOLDED_TOP_LEVEL_KEYS}
        for field in (old.pagination.response_field, new.pagination.response_field):
            if field is not None and field.startswith(ROOT):
                fold_paths.add(field)
        kept: list[Change] = []
        folded: list[Change] = []
        for change in field_changes:
            target = folded if {change.path, change.new_path} & fold_paths else kept
            target.append(change)
        if folded:
            pagination.details["folded"] = [
                {"id": c.id, "kind": c.kind, "path": c.path, "new_path": c.new_path}
                for c in _sorted(folded)
            ]
        field_changes = kept
        changes.append(pagination)

    changes.extend(field_changes)
    return _sorted(changes)  # 8


# --------------------------------------------------------------------------- fields


def _diff_fields(old: Shape, new: Shape, make: _Maker) -> list[Change]:
    removed: dict[str, TypeInfo] = {}
    added: dict[str, TypeInfo] = {}
    changes: list[Change] = []

    for path, old_info in old.paths.items():
        if path == ROOT:
            continue
        # Collapse: a path whose parent is itself gone is covered by the parent's change.
        # An empty array in `new` has no element paths: that is no information, not removal.
        if path not in new.paths and _has_container(new, path):
            removed[path] = old_info

    for path, new_info in new.paths.items():
        if path == ROOT:
            continue
        if path not in old.paths and _has_container(old, path):
            added[path] = new_info

    for path in sorted(old.paths.keys() & new.paths.keys()):
        old_info, new_info = old.paths[path], new.paths[path]
        old_types, new_types = _non_null(old_info), _non_null(new_info)
        if old_types and new_types and old_types != new_types:
            changes.append(make("type_changed", path=path, old=old_types, new=new_types))
        if "null" in new_info.types and "null" not in old_info.types:
            changes.append(
                make(
                    "became_nullable",
                    path=path,
                    old=sorted(old_info.types),
                    new=sorted(new_info.types),
                )
            )
        old_presence, new_presence = old.presence(path), new.presence(path)
        if old_presence >= _PRESENT and 0 < new_presence < _PRESENT:
            changes.append(
                make(
                    "presence_dropped",
                    path=path,
                    old=round(old_presence, 4),
                    new=round(new_presence, 4),
                )
            )

    renames = _match_renames(removed, added)
    for old_path, new_path, score in renames:
        old_info, new_info = removed.pop(old_path), added.pop(new_path)
        details: dict[str, Any] = {}
        old_types, new_types = _non_null(old_info), _non_null(new_info)
        if old_types != new_types:
            details["type_change"] = {"old": old_types, "new": new_types}
        changes.append(
            make(
                "field_renamed",
                path=old_path,
                new_path=new_path,
                old=sorted(old_info.types),
                new=sorted(new_info.types),
                confidence=score,
                details=details,
            )
        )
    for path, info in removed.items():
        changes.append(make("field_removed", path=path, old=sorted(info.types)))
    for path, info in added.items():
        changes.append(make("field_added", path=path, new=sorted(info.types)))
    return changes


def _has_container(shape: Shape, path: str) -> bool:
    """True if ``path``'s parent exists in ``shape`` as the right kind of container.

    An object for a key child. For an element child, an array that has elements: an empty
    array says nothing about what its elements look like.
    """
    parent = parent_path(path)
    info = shape.paths.get(parent) if parent is not None else None
    if info is None:
        return False
    if last_segment(path) == "[]":
        return "array" in info.types and info.item_count > 0
    return "object" in info.types


def _non_null(info: TypeInfo) -> list[str]:
    return sorted(info.types - {"null"})


# --------------------------------------------------------------------------- renames


def _match_renames(
    removed: dict[str, TypeInfo], added: dict[str, TypeInfo]
) -> list[tuple[str, str, float]]:
    """Greedy one-to-one pairing of removed and added keys under the same parent."""
    removed_by_parent = _group_by_parent(removed)
    added_by_parent = _group_by_parent(added)
    candidates: list[tuple[float, str, str]] = []
    for parent, old_paths in removed_by_parent.items():
        new_paths = added_by_parent.get(parent, [])
        sole_pair = len(old_paths) == 1 and len(new_paths) == 1
        for old_path in old_paths:
            for new_path in new_paths:
                score = _rename_score(
                    removed[old_path], added[new_path], old_path, new_path, sole_pair
                )
                if score >= RENAME_MIN_CONFIDENCE:
                    candidates.append((score, old_path, new_path))
    candidates.sort(key=lambda c: (-c[0], c[1], c[2]))
    used_old: set[str] = set()
    used_new: set[str] = set()
    pairs: list[tuple[str, str, float]] = []
    for score, old_path, new_path in candidates:
        if old_path in used_old or new_path in used_new:
            continue
        used_old.add(old_path)
        used_new.add(new_path)
        pairs.append((old_path, new_path, score))
    return pairs


def _group_by_parent(paths: Iterable[str]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for path in sorted(paths):
        if last_segment(path) == "[]":
            continue  # an array element has no name to rename
        parent = parent_path(path)
        if parent is not None:
            grouped.setdefault(parent, []).append(path)
    return grouped


def _rename_score(
    old: TypeInfo, new: TypeInfo, old_path: str, new_path: str, sole_pair: bool
) -> float:
    """The rounded rename score, or 0.0 for an incompatible pair."""
    old_hashes, new_hashes = set(old.example_hashes), set(new.example_hashes)
    if _non_null(old) != _non_null(new) and not old_hashes & new_hashes:
        return 0.0
    jaccard = 0.0
    if old_hashes and new_hashes:
        jaccard = len(old_hashes & new_hashes) / len(old_hashes | new_hashes)
    score = 0.6 * jaccard + 0.3 * _name_similarity(old_path, new_path) + 0.1 * sole_pair
    # Compare thresholds against the rounded score: 0.3 + 0.1 must not flip a threshold.
    return round(score, 2)


def _name_similarity(old_path: str, new_path: str) -> float:
    old_name = (last_segment(old_path) or "").lower()
    new_name = (last_segment(new_path) or "").lower()
    if old_name and new_name and (old_name in new_name or new_name in old_name):
        return 1.0
    ratio = SequenceMatcher(None, old_name, new_name).ratio()
    return ratio if ratio >= 0.5 else 0.0


# --------------------------------------------------------------------------- helpers


class _Maker:
    """Builds ``Change`` objects for one endpoint, filling in the stable id."""

    def __init__(self, api: str, endpoint_id: str) -> None:
        self.api = api
        self.endpoint_id = endpoint_id

    def __call__(
        self,
        kind: ChangeKind,
        *,
        path: str | None = None,
        new_path: str | None = None,
        old: Any = None,
        new: Any = None,
        confidence: float = 1.0,
        details: dict[str, Any] | None = None,
    ) -> Change:
        return Change(
            id=_change_id(self.api, self.endpoint_id, kind, path, new_path, old, new),
            api=self.api,
            endpoint_id=self.endpoint_id,
            kind=kind,
            path=path,
            new_path=new_path,
            old=old,
            new=new,
            confidence=confidence,
            details=details or {},
        )


def _change_id(
    api: str,
    endpoint_id: str,
    kind: str,
    path: str | None,
    new_path: str | None,
    old: Any,
    new: Any,
) -> str:
    text = "|".join(
        [
            api,
            endpoint_id,
            kind,
            path or "",
            new_path or "",
            json.dumps(old, sort_keys=True),
            json.dumps(new, sort_keys=True),
        ]
    )
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _sorted(changes: Iterable[Change]) -> list[Change]:
    return sorted(
        changes,
        key=lambda c: (
            c.api,
            c.endpoint_id,
            _KIND_ORDER[c.kind],
            c.path or "",
            c.new_path or "",
            c.id,
        ),
    )
