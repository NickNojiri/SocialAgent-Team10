"""Find the JSON blob a platform embeds in its page HTML (use case 34).

Live TikTok and YouTube pages carry the full post (caption, author, place tag) in a
script the page hydrates from, while their og: tags hold a cut-down copy. These
helpers pull that JSON out of the captured HTML — no network, no page handle — and
return None when it isn't there, so callers fall back to og: tags.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

_DECODER = json.JSONDecoder()


def script_json(html: Optional[str], script_id: str) -> Optional[Any]:
    """The JSON body of <script id="script_id" ...>…</script>, parsed."""
    if not html:
        return None
    match = re.search(
        r'<script[^>]*\bid="' + re.escape(script_id) + r'"[^>]*>(.*?)</script>',
        html, re.DOTALL | re.IGNORECASE,
    )
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def assigned_json(html: Optional[str], variable: str) -> Optional[Any]:
    """The object in `var variable = {...};` (or `variable = {...}`), parsed."""
    if not html:
        return None
    match = re.search(r"\b" + re.escape(variable) + r"\s*=\s*\{", html)
    if not match:
        return None
    try:
        value, _end = _DECODER.raw_decode(html, match.end() - 1)
    except json.JSONDecodeError:
        return None
    return value


def dig(data: Any, *path: Any) -> Any:
    """data[path[0]][path[1]]…, or None as soon as a step is missing."""
    for key in path:
        if isinstance(data, dict):
            data = data.get(key)
        elif isinstance(data, list) and isinstance(key, int) and -len(data) <= key < len(data):
            data = data[key]
        else:
            return None
    return data


def text(value: Any) -> Optional[str]:
    """A non-empty stripped string, else None."""
    return value.strip() or None if isinstance(value, str) else None
