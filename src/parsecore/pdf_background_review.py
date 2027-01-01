"""Look for two oblique lines behind a disputed, short horizontal OCR box.

This is evidence for a separate layer review only. Never adopt a rotated
reading, infer a watermark's legal role, or waive a decision on this basis.
"""

from __future__ import annotations

import hashlib
import math
from itertools import chain


def _projection_angle(gray, radius):
    """Require a distinct diagonal baseline in the full circular neighborhood."""
    import numpy as np

    y, x = np.nonzero(gray < 236)
    x, y = x - radius, y - radius
    keep = x * x + y * y < radius * radius
    x, y = x[keep], y[keep]
    if len(x) < radius or len(x) > radius*radius:
        return None
    scores = []
    for degree in range(-90, 90):
        theta = math.radians(degree)
        rows = np.rint(x * math.sin(theta) + y * math.cos(theta)).astype(int)
        counts = np.bincount(rows + radius)
        scores.append(int(counts @ counts))
    best = max(scores)
    angle = scores.index(best) - 90
    if (30 <= abs(angle) <= 60 and best > 3 * np.median(scores)
            and best > 2 * max(scores[0], scores[90])):
        return angle
    return None


def _two_lines(gray, width, height, recognize, threshold):
    import cv2
    import numpy as np

    # The input is six box heights square. Rotate the central four, without
    # padding, and account for *all* nonwhite pixels of the original box.
    c = 3 * height
    radius = 2 * height
    inner = gray[height:-height, height:-height]
    if inner.min() < 180:
        return None
    angle = _projection_angle(inner, radius)
    if angle is None:
        return None
    x, y = c - width // 2, c - height // 2
    matrix = cv2.getRotationMatrix2D((x + width / 2, y + height / 2), -angle, 1)
    matrix[:, 2] += (radius - x - width / 2, radius - y - height / 2)
    size = (2 * radius, 2 * radius)
    aligned = cv2.warpAffine(gray, matrix, size)
    if aligned.min() < 180:
        return None
    ink = np.zeros_like(gray)
    ink[y:y+height, x:x+width] = (gray[y:y+height, x:x+width] < 255) * 255
    footprint = cv2.warpAffine(ink, matrix, size) > 0
    total = footprint.sum()
    if not total:
        return None
    rows = (aligned < 242).any(axis=1)
    edges = np.flatnonzero(np.diff(np.r_[0, rows, 0])).reshape(-1, 2)
    covered = np.zeros_like(rows)
    crops = []
    pad = max(2, int(height * 0.06))
    for start, end in edges:
        if not footprint[start:end].any():
            continue
        if (not 0.16 * height <= end - start <= 0.55 * height
                or footprint[start:end].sum() < 0.08 * total
                or start < pad or end + pad > len(rows)
                or rows[start-pad:start].any() or rows[end:end+pad].any()):
            return None
        # Allow at most two edge pixels from interpolation. A third band
        # crossing the fragment, however faint, cannot be a two-line match.
        covered[start-2:end+2] = True
        strip = aligned[start-pad:end+pad]
        if not all((part < 236).any() for part in np.array_split(strip, 4, axis=1)):
            return None
        enhanced = cv2.normalize(strip, None, 0, 255, cv2.NORM_MINMAX)
        crops.extend(cv2.cvtColor(im, cv2.COLOR_GRAY2BGR) for im in (strip, enhanced))
    if len(crops) != 4 or footprint[~covered].any():
        return None

    results, _ = recognize(crops)
    if len(results) != 4:
        return None
    for text, score in results:
        if (not isinstance(text, str) or sum(ch.isalnum() for ch in text) < 8
                or not max(threshold, 0.85) <= score <= 1):
            return None
    if results[0][0] == results[1][0] and results[2][0] == results[3][0]:
        return angle
    return None


def background_evidence(page, raster, box, recognize, threshold):
    """Return clockwise correction in degrees, never any recognized content.

    Called only for light image patches already eligible for grouping. The
    caller must also verify repetition and conflicting first-pass readings.
    """
    try:
        import numpy as np

        if not 0 <= threshold <= 1:
            return None
        left, top, right, bottom = box
        for obj in chain(page.chars, page.lines, page.rects, page.curves, page.annots):
            if (left < obj["x1"] and obj["x0"] < right
                    and top < obj["bottom"] and obj["top"] < bottom):
                return None
        sx, sy = raster.width / page.width, raster.height / page.height
        x0, y0, x1, y1 = round(left * sx), round(top * sy), round(right * sx), round(bottom * sy)
        width, height = x1 - x0, y1 - y0
        if not (24 <= height <= 256 and 0.75 * height <= width <= 1.25 * height):
            return None
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        half = 3 * height
        if min(cx, cy, raster.width - cx, raster.height - cy) < half:
            return None
        patch = raster.crop((cx - half, cy - half, cx + half, cy + half))
        rgb = np.asarray(patch)
        if (patch.mode != "RGB" or not np.array_equal(rgb[:, :, 0], rgb[:, :, 1])
                or not np.array_equal(rgb[:, :, 0], rgb[:, :, 2])):
            return None
        # Document-local only. Check native objects on every occurrence,
        # then reuse a decision only for the entire identical six-height view.
        cache = vars(page.pdf).setdefault("_oblique_patch_angles", {})
        key = (width, height, threshold, recognize, hashlib.sha256(patch.tobytes()).digest())
        if key not in cache:
            cache[key] = _two_lines(rgb[:, :, 0], width, height, recognize, threshold)
        return cache[key]
    except Exception:
        # Optional local OCR / image dependencies and malformed PDF objects
        # must leave the original recognition-review item untouched.
        return None
