"""Find unusable PDF glyph references without returning source readings."""

from copy import deepcopy
import re
import unicodedata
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


# PdfTextParser synthesizes this description when no caption was found.
# Extracting a one-page part resets its page number; neither number is text.
_FIGURE_PLACEHOLDER = re.compile(r"第\s*\d+\s*页图示区域")


def anchor_issues(expected: Mapping):
    """Report unusable labels without exposing source values."""
    for issue in encoding_issues(expected):
        yield {"code": "undecoded_anchor", **issue}
    for field in _ANCHORS:
        values = expected.get(field)
        if field == "mustNotBeHeading" or not isinstance(values, list):
            continue
        for index, value in enumerate(values, 1):
            if isinstance(value, str) and _FIGURE_PLACEHOLDER.fullmatch(value.strip()):
                yield {"code": "generated_figure_anchor", "field": field, "index": index}


def draft_encoding_revision(page: Mapping, changes: list[dict]) -> dict:
    """Apply exact, one-based substitutions to a copy. Never transfer approval.

    The caller selects the controlled source page and retains the evidence for
    each proposed anchor. This is an editing aid, not a verification step.
    """
    if page.get("review_status") != "approved" or not page.get("id"):
        raise ValueError("approved_source_page_required")
    draft = deepcopy(dict(page))
    expected = draft["expected"]
    issues = list(encoding_issues(expected))
    if not issues:
        raise ValueError("no_encoding_issues")
    revised = []
    for change in changes:
        old, new = change["original_anchor"], change["proposal"]
        if (change.get("page_id") != page["id"] or not isinstance(old, str)
                or not _UNDECODED.search(old) or not isinstance(new, str) or not new.strip()
                or _UNDECODED.search(new) or _FIGURE_PLACEHOLDER.fullmatch(new.strip())
                or any(unicodedata.category(c) in ("Cc", "Co", "Cn", "Cs") for c in new)):
            raise ValueError("invalid_anchor_revision")
        refs = [{"field": key, "index": i} for key in _ANCHORS
                for i, value in enumerate(expected.get(key, []), 1) if value == old]
        supplied = change["refs"]
        if (not refs or len(supplied) != len(refs)
                or any(ref not in supplied for ref in refs)
                or any(type(ref["index"]) is not int for ref in supplied)):
            raise ValueError("stale_anchor_references")
        for ref in refs:
            values = expected[ref["field"]]
            if any(new.strip() == v.strip() for v in values):
                raise ValueError("duplicate_anchor_revision")
            values[ref["index"] - 1] = new
        revised.extend(refs)
    draft.update(review_status="pending", review={}, encoding_revision={
        "revised": revised, "unresolved": list(encoding_issues(expected)),
    })
    return draft
