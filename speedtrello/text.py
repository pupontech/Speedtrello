"""Text handling for data fetched from Trello.

Trello content is untrusted input. Card names, descriptions, comments, and
checklist items can contain invisible characters or strings that imitate the
trust markers used by the CLI. Clean every Trello-derived string before it is
printed or embedded in output.
"""
from __future__ import annotations

import re

UNTRUSTED_BEGIN = "<<<UNTRUSTED_TRELLO_DATA>>>"
UNTRUSTED_END = "<<<END_UNTRUSTED_TRELLO_DATA>>>"

_INVISIBLE_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)
_DELIMITER_PREFIX_RE = re.compile(r"<<<")


def sanitize_untrusted_text(text) -> str:
    if text is None:
        return ""
    value = str(text)
    value = _INVISIBLE_RE.sub("", value)
    value = _DELIMITER_PREFIX_RE.sub("< <<", value)
    return value


def flatten_text(text, max_len=None) -> str:
    if text is None:
        return ""
    value = sanitize_untrusted_text(str(text))
    value = re.sub(r"\s+", " ", value).strip()
    if max_len is not None:
        try:
            limit = max(0, int(max_len))
        except (TypeError, ValueError):
            limit = None
        if limit is not None and len(value) > limit:
            if limit <= 3:
                value = value[:limit]
            else:
                value = value[: limit - 3].rstrip() + "..."
    return value
