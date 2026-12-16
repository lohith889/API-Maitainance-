"""Pagination changes are never edited automatically: this explains how to adapt the loop.

``suggest`` returns a short account of what changed, where the old paging loop is, and a code
sketch of the new loop. ``plan`` wraps it in a ``FixResult`` with no edits.
"""

from __future__ import annotations

from driftpilot.classify import Finding, relative_path
from driftpilot.config import DriftConfig
from driftpilot.fixers.edit import FixResult
from driftpilot.shape import last_segment, parent_path
from driftpilot.usage import UsageIndex


def plan(finding: Finding, usage: UsageIndex, cfg: DriftConfig) -> FixResult:
    return FixResult(edits=[], suggestion=suggest(finding, usage, cfg))


def suggest(finding: Finding, usage: UsageIndex, cfg: DriftConfig) -> str:
    change = finding.change
    old, new = change.old or {}, change.new or {}
    endpoint = cfg.endpoint(change.api, change.endpoint_id)
    path = endpoint.path or ""
    lines = [
        f"{change.api}.{change.endpoint_id} now pages by {_describe(new)}; "
        f"it used to page by {_describe(old)}."
    ]
    for site in usage.pagination_sites:
        if (site.api, site.endpoint_id) != (change.api, change.endpoint_id):
            continue
        sent = (
            f"sends {site.request_param!r}" if site.request_param else "sends no paging parameter"
        )
        read = f"reads {site.response_field!r}" if site.response_field else "reads no paging field"
        lines.append(
            f"Your loop at {relative_path(site.file, cfg.config_dir)}:{site.line} "
            f"{sent} and {read}."
        )
    lines += ["", "A loop for the new scheme:", "", *_sketch(new, path)]
    return "\n".join(lines)


def _describe(style: dict) -> str:
    name = style.get("style", "none")
    parts = []
    if style.get("request_param"):
        parts.append(f"request parameter {style['request_param']!r}")
    if style.get("response_field"):
        parts.append(f"response field {style['response_field']!r}")
    return f"{name} ({', '.join(parts)})" if parts else str(name)


def _body_read(field: str | None, default: str) -> str:
    """``$.next_cursor`` as the Python expression ``body["next_cursor"]``."""
    if field and field.startswith("$") and parent_path(field) == "$":
        key = last_segment(field)
        if key:
            return f'body["{key}"]'
    return default


def _sketch(new: dict, path: str) -> list[str]:
    """The new loop as valid Python. ``base_params`` stands for the parameters you send today."""
    style = new.get("style", "none")
    param = new.get("request_param")
    field = new.get("response_field")
    get = f'client.get("{path}", params=params)'
    if style == "cursor":
        param = param or "cursor"
        token = _body_read(field, 'body["next_cursor"]')
        return [
            "cursor = None",
            "while True:",
            "    params = dict(base_params)",
            "    if cursor:",
            f'        params["{param}"] = cursor',
            f"    body = {get}.json()",
            '    ...  # use body["data"]',
            f"    cursor = {token}",
            "    if cursor is None:",
            "        break",
        ]
    if style == "page":
        param = param or "page"
        more = _body_read(field, 'body["has_more"]')
        return [
            "page = 1",
            "while True:",
            f'    params = {{**base_params, "{param}": page}}',
            f"    body = {get}.json()",
            '    ...  # use body["data"]',
            f"    if not {more}:",
            "        break",
            "    page += 1",
        ]
    if style == "offset":
        param = param or "offset"
        return [
            "offset = 0",
            "while True:",
            f'    params = {{**base_params, "{param}": offset}}',
            f"    body = {get}.json()",
            '    items = body["data"]',
            "    if not items:",
            "        break",
            "    offset += len(items)",
        ]
    if style == "link":
        return [
            f'url = "{path}"',
            "while url:",
            "    response = client.get(url)",
            "    body = response.json()",
            '    ...  # use body["data"]',
            '    url = response.links.get("next", {}).get("url")  # from the Link header',
        ]
    return [
        f"body = {get}.json()  # one request: the endpoint no longer pages",
        '...  # use body["data"]',
    ]
