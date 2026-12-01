"""Top comments from a captured page's embedded JSON (Track A #15).

Many "where is this?" reels name the place only in the comments. Instagram ships the
comments it shows in the page's `<script type="application/json">` blobs, under a key
with "comment" in its name (`edge_media_to_parent_comment`, `edge_media_preview_comment`,
`xdt_api__v1__media__media_id__comments__connection`, …), as `edges[].node` or as a
plain list; each comment has `text` and `owner`/`user` → `username`. This walks every
such blob instead of pinning one key, so a renamed key still works.

No network and no page handle: it reads the HTML the fetch already captured, and
returns [] when the page has no comments (logged-out pages often don't).
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from src.ingestion.extractors.embedded_json import dig, text
from src.ingestion.schemas.snapshot import PostComment

TOP_N = 10                  # "the top ~10 comments"
_MAX_CHARS = 300            # a comment longer than this is an essay, not a place name
_MAX_SCRIPT = 5_000_000     # don't parse a pathological blob
_JSON_SCRIPT = re.compile(
    r'<script[^>]*\btype="application/(?:ld\+)?json"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)


def comments_from_html(html: Optional[str], limit: int = TOP_N) -> list[PostComment]:
    """Up to `limit` distinct comments, in page order."""
    if not html:
        return []
    out: list[PostComment] = []
    seen: set[tuple[Optional[str], str]] = set()
    for match in _JSON_SCRIPT.finditer(html):
        body = match.group(1)
        if "comment" not in body.lower() or len(body) > _MAX_SCRIPT:
            continue
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            continue
        _walk(data, out, seen, limit)
        if len(out) >= limit:
            break
    return out[:limit]


def _walk(data: Any, out: list[PostComment], seen: set, limit: int, depth: int = 0) -> None:
    if len(out) >= limit or depth > 40:
        return
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(key, str) and "comment" in key.lower():
                for node in _nodes(value):
                    _add(node, out, seen, limit)
            _walk(value, out, seen, limit, depth + 1)
    elif isinstance(data, list):
        for item in data:
            _walk(item, out, seen, limit, depth + 1)


def _nodes(value: Any) -> list:
    if isinstance(value, dict) and isinstance(value.get("edges"), list):
        return [edge.get("node") if isinstance(edge, dict) else None for edge in value["edges"]]
    if isinstance(value, list):
        return value
    return []


def _add(node: Any, out: list[PostComment], seen: set, limit: int) -> None:
    if len(out) >= limit or not isinstance(node, dict):
        return
    body = text(node.get("text"))
    if not body:
        return
    author = text(dig(node, "owner", "username")) or text(dig(node, "user", "username"))
    key = (author, body)
    if key in seen:
        return
    seen.add(key)
    out.append(PostComment(author=author, text=body[:_MAX_CHARS]))
