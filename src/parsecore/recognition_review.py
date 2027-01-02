"""Itemized recognition exceptions. Readings stay on the original preview blocks."""

import math
from collections.abc import Mapping
from itertools import chain
from typing import Any

from .garble import _CID_TOKEN_RE


_REGION_REASONS = ("image_overlap", "uncovered_ink", "line_not_confirmed", "masked_table", "unverified_region", "line_not_located", "missed_ocr_line")
_IMAGE_DETAILS = ("image_without_line", "image_uncovered_ink", "outside_image_ink",
                  "image_line_conflict", "image_line_unconfirmed")
_LINE_REASONS = ("ocr_numeric_conflict", "ocr_text_conflict", "native_ocr_conflict", "ocr_unconfirmed_fragment")


def _finite(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _rectangle(box):
    return (isinstance(box, (list, tuple)) and len(box) == 4 and all(map(_finite, box))
            and box[0] < box[2] and box[1] < box[3])


def _review_hints(item, evidence):
    if item.get("region_reason") == "image_overlap" and evidence.get("image_detail") in _IMAGE_DETAILS:
        item["image_detail"] = evidence["image_detail"]
    if "image_detail" in item or item["code"] == "ocr_numeric_conflict":
        focus, box = evidence.get("review_bbox"), evidence.get("bbox")
        if (_rectangle(focus) and _rectangle(box)
                and all(box[i] <= focus[i] < focus[i+2] <= box[i+2] for i in (0, 1))):
            item["review_bbox"] = list(focus)
    if item["code"] == "ocr_unresolved_cell":
        if evidence.get("status") in (
            "candidate", "insufficient_confidence", "conflict", "edge_or_rule", "complex_ink", "ink_present",
            "possible_grid_rule", "cell_recheck_failed", "secondary_render_failed", "secondary_render_unavailable",
            "insufficient_resolution", "numeric_order_changed",
        ):
            item["cell_detail"] = evidence["status"]
        if evidence.get("cell_evidence") in (
            "exact", "conflict", "secondary_conflict", "secondary_only", "unconfirmed", "unavailable",
            "secondary_glyph_aligned",
        ):
            item["cell_evidence"] = evidence["cell_evidence"]
    if item["code"] == "ocr_numeric_conflict":
        if evidence.get("numeric_evidence") in (
            "secondary_original_glyph", "secondary_candidate_glyph", "secondary_original_line",
            "secondary_candidate_line", "secondary_inconclusive", "secondary_context_conflict",
        ):
            item["numeric_evidence"] = evidence["numeric_evidence"]
        if evidence.get("numeric_detail") in (
            "original_to_candidate", "candidate_to_original", "local_disagreement",
            "mask_unconfirmed", "glyph_unaligned", "line_unconfirmed", "multiple_edits", "glyph_supported",
        ):
            item["numeric_detail"] = evidence["numeric_detail"]
        index = evidence.get("numeric_character_index")
        text = evidence.get("text")
        if type(index) is int and isinstance(text, str) and 0 <= index < len(text):
            item["numeric_character_index"] = index
    if item.get("region_reason") == "missed_ocr_line":
        if evidence.get("detection_method") == "glyph_run_and_visible_ink":
            item["detection_method"] = "glyph_run_and_visible_ink"
        if evidence.get("line_detail") in (
            "context_conflict", "crop_conflict", "numeric_unverified", "image_overlap",
            "context_unconfirmed", "unverified_render", "duplicate_text", "non_prose",
            "split_context", "partial_context", "extended_row", "extended_row_conflict",
            "secondary_conflict", "secondary_unconfirmed", "clipped_row", "context_misaligned",
        ):
            item["line_detail"] = evidence["line_detail"]
        for key in ("crop_agreement", "context_agreement", "secondary_agreement", "secondary_crop_agreement"):
            if evidence.get(key) in ("exact", "spacing_only", "conflict", "unavailable"):
                item[key] = evidence[key]
        box, extended = evidence.get("bbox"), evidence.get("extended_bbox")
        width, height = evidence.get("page_width"), evidence.get("page_height")
        if (_rectangle(box) and _rectangle(extended) and _finite(width) and _finite(height)
                and 0 < width <= 1440 and 0 < height <= 1440 and width * height <= 900_000
                and 0 <= extended[0] <= box[0] < box[2] <= extended[2] <= width
                and 0 <= extended[1] <= box[1] < box[3] <= extended[3] <= height
                and max(box[1] - extended[1], extended[3] - box[3]) <= (box[3] - box[1]) / 2):
            item["extended_bbox"] = list(extended)
        for key in ("split_context_exact", "partial_context", "extended_row_overlap", "extended_spacing_only",
                    "context_located", "context_aligned", "context_low_confidence", "numeric_candidate",
                    "secondary_located", "secondary_aligned", "secondary_low_confidence"):
            if type(evidence.get(key)) is bool:
                item[key] = evidence[key]
    if item["code"] == "ocr_unconfirmed_fragment":
        kind = evidence.get("fragment_evidence")
        if kind in ("ink_present", "unresolved"):
            item["fragment_evidence"] = kind
        elif kind == "repeated_image_patch":
            group, pages = evidence.get("fragment_group"), evidence.get("fragment_pages")
            if type(group) is int and group >= 1 and type(pages) is int and pages >= 3:
                item.update(fragment_evidence=kind, fragment_group=group, fragment_pages=pages)
                angle = evidence.get("background_angle")
                if (type(angle) is int and 30 <= abs(angle) <= 60
                        and evidence.get("background_excluded") is True):
                    item.update(background_angle=angle, background_excluded=True)


def recognition_items(blocks):
    items = []
    seen = set()
    for block in blocks:
        meta = block.metadata or {}
        page = meta.get("page", 1)

        def add(code, evidence, *, page_level=False):
            # A merged paragraph may start on a different physical page.
            source_page = evidence.get("page_number") if evidence.get("line_id") else None
            if type(source_page) is not int or source_page < 1:
                source_page = page
            item = {"code": code, "page": source_page, "block_id": block.block_id}
            if page_level and evidence.get("region_reason") in _REGION_REASONS:
                item["region_reason"] = evidence["region_reason"]
            if not page_level and "table_index" in meta and code not in _LINE_REASONS:
                item["table_index"] = meta["table_index"]
            for key in ("row_index", "col_index", "source_row_index", "line_id", "bbox"):
                if evidence.get(key) is not None:
                    item[key] = evidence[key]
            # Page diagnostics repeat on each block. A line can span two paragraphs.
            if page_level or item.get("line_id"):
                key = (source_page, str(code), str(item.get("line_id")), str(item.get("bbox", ())))
                if key in seen:
                    return
                seen.add(key)
            _review_hints(item, evidence)
            items.append(item)

        if meta.get("ocr_error_reason"):
            add("ocr_failed", {}, page_level=True)
        for failure in meta.get("ocr_region_failures") or ():
            add("ocr_region_failure", failure if isinstance(failure, Mapping) else {}, page_level=True)
        if _CID_TOKEN_RE.search(block.content or ""):
            add("cid_garble", meta)
        if block.type == "table":
            for note in meta.get("native_cell_review") or ():
                if isinstance(note, Mapping) and note.get("status") == "needs_review":
                    code = ("superscript_symbol_conflict" if note.get("reason") == "superscript_symbol_conflict"
                            else "native_cell_ambiguous")
                    add(code, note)
            for note in meta.get("ocr_unresolved_cells") or ():
                add("ocr_unresolved_cell", note if isinstance(note, Mapping) else {})
        for line in chain(meta.get("lines") or (), meta.get("unassigned_ocr_reviews") or ()):
            if not isinstance(line, Mapping):
                continue
            if line.get("review_reason"):
                code = line["review_reason"]
                add(code if code in _LINE_REASONS else "line_conflict", line)
            if block.type == "table" and line.get("context_candidate") is not None:
                add("ocr_context_conflict", line)
    return items


def review_items(run_id, report):
    findings = ((report or {}).get("metrics") or {}).get("review_items") or ()
    return [dict(item, item_id=f"{run_id}:{i}") for i, item in enumerate(findings, 1)]


def accepted_decisions(items, reviewed) -> list[dict[str, Any]] | None:
    """Reject omissions, duplicates, foreign IDs and decisions requiring edits."""
    submitted = reviewed.get("review_decisions")
    if not isinstance(submitted, list) or len(submitted) != len(items):
        return None
    if not all(isinstance(reviewed.get(k), str) and reviewed[k].strip() for k in ("reviewer", "reason")):
        return None
    remaining = {item["item_id"] for item in items}
    decisions = []
    for entry in submitted:
        if not isinstance(entry, Mapping) or entry.get("decision") != "accept_as_is":
            return None
        key, reason = entry.get("item_id"), entry.get("reason")
        if not isinstance(key, str) or key not in remaining or not isinstance(reason, str) or not reason.strip():
            return None
        remaining.remove(key)
        decisions.append({"item_id": key, "decision": "accept_as_is", "reason": reason.strip()})
    return decisions if not remaining else None
