"""Flag competing local readings of short or digit-heavy PDF body lines."""

from __future__ import annotations

import math
import unicodedata

from .quality import _VERY_SHORT_LEN, _is_numeric_heavy


def _compact(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def _targets(lines):
    jobs = []
    for line in lines:
        if line.get("source_kind") != "pdf_ocr_fallback" or line.get("review_reason"):
            continue
        text = _compact(line.get("text") or "")
        score = line.get("confidence")
        if not text or not isinstance(score, (float, int)) or not 0 <= score < 0.90:
            continue
        numeric = _is_numeric_heavy(text)
        short = len(text) < _VERY_SHORT_LEN
        # Short fragments include many isolated glyphs. Reserve the second
        # pass for weak ones, prioritizing longer digit-heavy fields.
        if (not numeric and not short) or (short and score >= 0.70):
            continue
        box = line.get("bbox")
        if not isinstance(box, (tuple, list)) or len(box) != 4:
            continue
        if not all(isinstance(v, (float, int)) and math.isfinite(v) for v in box):
            continue
        jobs.append(((short, score), line, text, box))
    return sorted(jobs, key=lambda item: item[0])[:4]


def mark_body_conflicts(page, lines, recognize, threshold):
    """Keep first-pass values. A repeated alternate is a review hint only."""
    if any("_scan_grid" in line or "row_index" in line for line in lines):
        return
    jobs = _targets(lines)
    if not jobs:
        return
    import numpy as np

    # Bound the extra render, including the complete media box used by
    # pdfplumber for cropped pages. Skip nonstandard page coordinates.
    width, height = page.width, page.height
    bounds = (0, 0, width, height)
    if not (0 < width <= 1440 and 0 < height <= 1440 and width * height <= 900_000):
        return
    for attr in ("bbox", "cropbox", "mediabox"):
        if tuple(getattr(page, attr, None) or bounds) != bounds:
            return
    try:
        raster = page.to_image(resolution=300).original.convert("RGB")
    except Exception:
        return
    sx, sy = raster.width / width, raster.height / height
    for _, line, text, (left, top, right, bottom) in jobs:
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            continue
        w, h = (right - left) * sx, (bottom - top) * sy
        if not (8 <= h <= 256 and 4 <= w <= min(2048, 40 * h)):
            continue
        crops = []
        for pad in (0, (bottom - top) * 0.08):
            box = (
                max(0, math.floor((left - pad) * sx)),
                max(0, math.floor((top - pad) * sy)),
                min(raster.width, math.ceil((right + pad) * sx)),
                min(raster.height, math.ceil((bottom + pad) * sy)),
            )
            crops.append(np.asarray(raster.crop(box)))
        if crops[0].shape == crops[1].shape:
            continue
        # Batch only the two views of this line. Other line widths change
        # recognizer padding and may change the result.
        try:
            ((first, a), (second, b)), _ = recognize(crops)
            if not all(math.isfinite(c) and c >= max(0.80, threshold) for c in (a, b)):
                continue
        except Exception:
            continue
        if not isinstance(first, str) or not isinstance(second, str):
            continue
        other = _compact(first)
        if not other or other == text or other != _compact(second):
            continue
        digits = "".join(c for c in text if c.isdigit())
        alternate = "".join(c for c in other if c.isdigit())
        line["review_reason"] = (
            "ocr_numeric_conflict" if digits != alternate else "ocr_text_conflict"
        )
        line["review_candidate"] = first.strip()
