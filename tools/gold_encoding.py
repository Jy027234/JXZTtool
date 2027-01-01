"""Find unusable PDF glyph references without returning source readings."""

import re
from collections.abc import Mapping

_ANCHORS = ("anchors", "orderedAnchors", "criticalTokens", "tableAnchors", "mustNotBeHeading")
_UNDECODED = re.compile(r"\(cid:\d+\)|\ufffd", re.IGNORECASE)


def encoding_issues(expected: Mapping):
    """Return one-based field positions. Never skip the corresponding label."""
    for field in _ANCHORS:
        values = expected.get(field)
        if isinstance(values, list):
            for index, value in enumerate(values, start=1):
                if isinstance(value, str) and _UNDECODED.search(value):
                    yield {"field": field, "index": index}
