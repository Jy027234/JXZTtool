"""Flag competing local readings of short or digit-heavy PDF body lines."""

from __future__ import annotations

import hashlib
import math
import unicodedata

from .pdf_background_review import background_evidence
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


def _fragment_patch(page, raster, box):
    """Compare complete, same-position RGB patches, including the surrounding margin."""
    # Round outwards on a fixed point grid to allow small detector jitter.
    # Nothing is resized, binarized, masked, or compared approximately.
    left, top, right, bottom = box
    sx, sy = raster.width / page.width, raster.height / page.height
    bounds = (
        math.floor(left / 8) * 8, math.floor(top / 8) * 8,
        math.ceil(right / 8) * 8, math.ceil(bottom / 8) * 8,
    )
    pixels = (
        math.floor(bounds[0] * sx), math.floor(bounds[1] * sy),
        min(raster.width, math.ceil(bounds[2] * sx)),
        min(raster.height, math.ceil(bounds[3] * sy)),
    )
    patch = raster.crop(pixels)
    if patch.convert("L").getextrema()[0] < 180:
        return None
    images = []
    for image in getattr(page, "images", ()):
        x0, y0, x1, y1 = (image[k] for k in ("x0", "top", "x1", "bottom"))
        if max(left, x0) < min(right, x1) and max(top, y0) < min(bottom, y1):
            images.append((x0, y0, x1, y1))
    if not images:
        return None
    layout = (page.width, page.height, raster.size, pixels, sorted(images))
    check = hashlib.sha256(repr(layout).encode("ascii"))
    check.update(patch.tobytes())
    return check.hexdigest()


def group_fragment_evidence(layouts):
    """Rebuild document-local review groups after loading fresh or cached OCR."""
    groups = {}
    for layout in layouts:
        for line in layout.ocr_lines:
            key = line.pop("_fragment_patch", None)
            angle = line.pop("_background_angle", None)
            if line.get("review_reason") != "ocr_unconfirmed_fragment":
                continue
            if line.get("fragment_evidence") == "ink_present":
                continue
            line["fragment_evidence"] = "unresolved"
            if isinstance(key, str) and len(key) == 64:
                groups.setdefault(key, []).append((layout.page_number, line, angle))
    index = 0
    for group in groups.values():
        pages = len({number for number, _, _ in group})
        if pages < 3:
            continue
        index += 1
        by_angle = {}
        for number, line, angle in group:
            if type(angle) is int and 30 <= abs(angle) <= 60:
                by_angle.setdefault(angle, []).append((number, line))
            # Repetition is not proof of a watermark. Every original reading
            # and every decision remains independently required.
            line.update(fragment_evidence="repeated_image_patch",
                        fragment_group=index, fragment_pages=pages)
        # Compare only members whose own wider crop corroborates the slant.
        for angle, subset in by_angle.items():
            if (len({p for p, _ in subset}) >= 3
                    and len({_compact(row["text"]) for _, row in subset}) >= 2):
                for _, row in subset:
                    row.update(background_angle=angle, fragment_disagreement=True)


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
                low, high = tight[0].convert("L").getextrema()
                if ink:
                    line["fragment_evidence"] = "ink_present"
                elif low != high:
                    try:
                        key = _fragment_patch(page, raster, line["bbox"])
                    except Exception:
                        # Incomplete image metadata must not lose the review.
                        key = None
                    if key:
                        line["_fragment_patch"] = key
                        angle = background_evidence(page, raster, line["bbox"], recognize, threshold)
                        if angle is not None:
                            line["_background_angle"] = angle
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
