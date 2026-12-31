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
        # Retain the original priority and cap. Use spare slots for isolated
        # glyphs that can be hallucinated over nearly empty regions.
        if not numeric and not short:
            continue
        if short and score >= (0.80 if len(text) <= 3 else 0.70):
            continue
        box = line.get("bbox")
        if not isinstance(box, (tuple, list)) or len(box) != 4:
            continue
        if not all(isinstance(v, (float, int)) and math.isfinite(v) for v in box):
            continue
        jobs.append(((short, score), line, text, box))
    return sorted(jobs, key=lambda item: item[0])[:4]


def _read_pair(recognize, crops, threshold):
    """Keep literal empty results distinct from weak or invalid readings."""
    import numpy as np

    if crops[0].size == crops[1].size:
        return None
    # Other lines in this batch can change recognizer padding and results.
    try:
        (first, second), _ = recognize([np.asarray(im) for im in crops])
        readings = {}
        for value, score in (first, second):
            if not isinstance(value, str) or not math.isfinite(score) or not 0 <= score <= 1:
                return None
            # RapidOCR can give an empty decode a tiny positive score.
            if value == "" and score < 0.01:
                readings[""] = ""
            elif score >= max(0.80, threshold) and _compact(value):
                readings.setdefault(_compact(value), value.strip())
            else:
                readings[None] = None
        return readings
    except Exception:
        return None


def mark_body_conflicts(page, lines, recognize, threshold):
    """Keep first-pass values. A repeated alternate is a review hint only."""
    if any("_scan_grid" in line or "row_index" in line for line in lines):
        return
    jobs = _targets(lines)
    if not jobs:
        return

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

        def crop(fraction):
            pad = (bottom - top) * fraction
            return raster.crop((
                max(0, math.floor((left - pad) * sx)),
                max(0, math.floor((top - pad) * sy)),
                min(raster.width, math.ceil((right + pad) * sx)),
                min(raster.height, math.ceil((bottom + pad) * sy)),
            ))

        tight = [crop(0), crop(0.08)]
        readings = _read_pair(recognize, tight, threshold)
        if not readings:
            continue
        empty = len(text) <= 3 and readings == {"": ""}
        alternatives = readings.keys() - {text, "", None}
        if empty:
            # Missing ink can also indicate a displaced box or a faint scan.
            # This is a location/recognition check, never a replacement value.
            ink = sum(tight[0].convert("L").histogram()[:180])
            if ink > tight[0].width * tight[0].height * 0.05:
                continue
        elif not alternatives:
            continue
        if len(readings) > 1 or empty:
            # Require corroboration from a tight view. Wider crops alone can
            # introduce adjacent glyphs. Never pick between tied alternatives.
            wide = [crop(0.16), crop(0.25)]
            if wide[0].size == tight[1].size:
                continue
            confirmation = _read_pair(recognize, wide, threshold)
            if not confirmation:
                continue
            if empty and confirmation == readings:
                line["review_reason"] = "ocr_unconfirmed_fragment"
                continue
            alternatives &= confirmation.keys()
        if len(alternatives) != 1:
            continue
        other = alternatives.pop()
        digits = "".join(c for c in text if c.isdigit())
        alternate = "".join(c for c in other if c.isdigit())
        line["review_reason"] = (
            "ocr_numeric_conflict" if digits != alternate else "ocr_text_conflict"
        )
        line["review_candidate"] = readings[other]
