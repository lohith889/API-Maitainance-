"""Byte-exact edits and their all-or-nothing application (CLAUDE.md section 4.11, S5, S6).

An ``Edit`` replaces ``source[start:end]`` with ``replacement``. All offsets are byte offsets
into the file as it was scanned, so before anything is written ``apply_edits`` checks that the
file still hashes to what the scan saw. Either every file is rewritten or none is: the new bytes
of every ``.py`` file are parsed first, and a write that fails half way puts the earlier files back.

Edits only ever change the bytes they name: CRLF line endings, non-ASCII text, comments and
formatting elsewhere in the file are never touched (S6).
"""

from __future__ import annotations

import ast
import contextlib
import difflib
import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Edit:
    file: Path
    start: int
    end: int
    replacement: bytes


class EditError(Exception):
    """An edit set cannot be applied safely. Nothing was written."""


@dataclass
class FixResult:
    edits: list[Edit]
    suggestion: str | None = None
    skipped_reason: str | None = None


def file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- splicing


def check_overlaps(edits: list[Edit]) -> None:
    """Raise EditError if two edits touch the same bytes. Edits of different files never do."""
    by_file: dict[Path, list[Edit]] = {}
    for edit in edits:
        by_file.setdefault(Path(edit.file), []).append(edit)
    for file_edits in by_file.values():
        _check_one_file(file_edits)


def _check_one_file(edits: list[Edit]) -> list[Edit]:
    ordered = sorted(edits, key=lambda e: (e.start, e.end))
    reach = -1  # the furthest byte any earlier edit replaces
    last_insert = -1
    for edit in ordered:
        if edit.start < 0 or edit.end < edit.start:
            raise EditError(f"{edit.file}: bad edit range {edit.start}..{edit.end}")
        if edit.start < reach:
            raise EditError(f"{edit.file}: edits overlap at byte {edit.start}")
        if edit.start == edit.end:
            if edit.start == last_insert:
                raise EditError(f"{edit.file}: two insertions at byte {edit.start}")
            last_insert = edit.start
        reach = max(reach, edit.end)
    return ordered


def splice(source: bytes, edits: list[Edit]) -> bytes:
    """Apply the edits of ONE file to its bytes. Pure. The edits may come in any order."""
    ordered = _check_one_file(list(edits))
    for edit in ordered:
        if edit.end > len(source):
            raise EditError(f"{edit.file}: edit range {edit.start}..{edit.end} is past the end")
    out = bytearray(source)
    for edit in reversed(ordered):  # from the end backwards, so earlier offsets stay valid
        out[edit.start : edit.end] = edit.replacement
    return bytes(out)


# --------------------------------------------------------------------------- applying


def apply_edits(
    edits: list[Edit],
    expected_hashes: dict[Path, str],
    *,
    allowed_roots: list[Path],
) -> dict[Path, tuple[bytes, bytes]]:
    """Write the edits, all or nothing. Returns ``{file: (old bytes, new bytes)}``.

    Every file must lie under ``allowed_roots`` and still hash to ``expected_hashes``; every
    ``.py`` file must parse after the edit. Only when all checks pass is anything written.
    """
    plan = preview_edits(edits, expected_hashes, allowed_roots=allowed_roots)
    written: list[Path] = []
    try:
        for path, (_, new) in plan.items():
            _write_atomic(path, new)
            written.append(path)
    except BaseException as exc:
        for path in written:  # put back what was already replaced
            with contextlib.suppress(OSError):
                _write_atomic(path, plan[path][0])
        raise EditError(f"could not write {path}: {exc}") from exc
    return plan


def preview_edits(
    edits: list[Edit],
    expected_hashes: dict[Path, str],
    *,
    allowed_roots: list[Path],
) -> dict[Path, tuple[bytes, bytes]]:
    """Run every check of ``apply_edits`` and return ``{file: (old, new)}`` without writing."""
    roots = [_resolve(root) for root in allowed_roots]
    hashes = {_resolve(path): digest for path, digest in expected_hashes.items()}
    grouped: dict[Path, list[Edit]] = {}
    for edit in edits:
        grouped.setdefault(_resolve(edit.file), []).append(edit)

    plan: dict[Path, tuple[bytes, bytes]] = {}
    for path in sorted(grouped, key=lambda p: p.as_posix()):
        if not any(path == root or root in path.parents for root in roots):
            raise EditError(f"{path}: outside the configured code paths; refusing to edit it")
        if path not in hashes:
            raise EditError(f"{path}: was not scanned, so the edit cannot be checked against it")
        try:
            old = path.read_bytes()
        except OSError as exc:
            raise EditError(f"{path}: cannot read it ({exc.strerror or exc})") from None
        if file_sha256(old) != hashes[path]:
            raise EditError(f"{path}: changed since the scan; run the scan again")
        new = splice(old, grouped[path])
        if path.suffix == ".py":
            try:
                ast.parse(new)
            except (SyntaxError, ValueError, RecursionError) as exc:
                raise EditError(f"{path}: the edit would not leave valid Python ({exc})") from None
        plan[path] = (old, new)
    return plan


def restore(backup: dict[Path, tuple[bytes, bytes]]) -> None:
    """Write the old bytes of every file in ``backup`` back."""
    errors = []
    for path, (old, _) in backup.items():
        try:
            _write_atomic(path, old)
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    if errors:
        raise EditError("could not restore: " + "; ".join(errors))


def unified_patch(backup: dict[Path, tuple[bytes, bytes]], root: Path) -> str:
    """A unified diff of ``backup`` with ``a/`` and ``b/`` paths relative to ``root``."""
    chunks = []
    for path in sorted(backup, key=lambda p: p.as_posix()):
        old, new = backup[path]
        if old == new:
            continue
        name = _relative(path, root)
        chunks.extend(
            difflib.unified_diff(
                _lines(old),
                _lines(new),
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
            )
        )
    return "".join(chunks)


# --------------------------------------------------------------------------- helpers


def read_scanned(file: Path, expected_hashes: dict[Path, str]) -> bytes | None:
    """The bytes of ``file`` if they are what the scan saw; None if it changed or is gone."""
    digest = expected_hashes.get(file)
    if digest is None:
        digest = expected_hashes.get(_resolve(file))
    try:
        data = Path(file).read_bytes()
    except OSError:
        return None
    return data if digest is not None and file_sha256(data) == digest else None


def _lines(data: bytes) -> list[str]:
    # keep the line endings: a CRLF file must show CRLF lines in its patch
    return data.decode("utf-8", errors="replace").splitlines(keepends=True)


def _resolve(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path)


def _relative(path: Path, root: Path) -> str:
    for candidate, base in ((path, root), (_resolve(path), _resolve(root))):
        try:
            return candidate.relative_to(base).as_posix()
        except ValueError:
            continue
    return path.as_posix()


def _write_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` through a temp file in the same directory."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        with contextlib.suppress(OSError):
            shutil.copymode(path, tmp_name)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
