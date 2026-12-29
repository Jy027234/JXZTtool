"""Re-read isolated numeric cells with the neighbouring printed labels in view."""

from __future__ import annotations

import logging
from math import isfinite

from .pdf_scan_layout import grid_cells


def _context_pairs(image, xs, ys, row, col):
    """Preserve all ink within each rule, skipping blank, clipped and tall crops."""
    import numpy as np

    parts = []
    y0, y1 = ys[row], ys[row + 1]
    margin = min(5, (y1 - y0) // 10)
    if margin < 2:
        return None
    for j in range(col - 1, col + 2):
        x0, x1 = xs[j], xs[j + 1]
        a = image[y0 + margin : y1 - margin, x0 + margin : x1 - margin]
        y, x = np.nonzero(a[:, :, 0] < 180)
        if (
            len(x) < 12
            or x.min() == 0
            or x.max() == a.shape[1] - 1
            or y.min() == 0
            or y.max() == a.shape[0] - 1
        ):
            return None
        if j == col:
            box = (
                int(x0 + margin + x.min()),
                int(y0 + margin + y.min()),
                int(x0 + margin + x.max() + 1),
                int(y0 + margin + y.max() + 1),
            )
        parts.append(a[y.min() : y.max() + 1, x.min() : x.max() + 1])

    heights = [len(p) for p in parts]
    if max(heights) > 1.6 * min(heights) or min(heights) < 6:
        return None

    def pair(left, right):
        h = max(len(left), len(right))
        w = left.shape[1] + right.shape[1] + 14
        strip = np.full((h + 10, w + 10, 3), 255, dtype=np.uint8)
        for x, part in ((5, left), (w + 5 - right.shape[1], right)):
            y = 5 + (h - len(part)) // 2
            strip[y : y + len(part), x : x + part.shape[1]] = part
        return strip

    return (
        box,
        pair(*parts[:2]),
        pair(*parts[1:]),
        np.pad(parts[1], ((5, 5), (5, 5), (0, 0)), constant_values=255),
    )


def recover_numeric_cells(rendered, grid, points, lines, recognize, threshold):
    """Require independent left/right matches. Never extrapolate a sequence."""
    import numpy as np

    bound = grid_cells(lines, *points)
    if not bound:
        return
    cells, located, _ = bound
    by_cell = {(r["row_index"], r["col_index"]): r for r in located}
    source = {r["line_id"]: r for r in lines}
    pixels = np.asarray(rendered)
    jobs, crops = [], []
    for i, row in enumerate(cells):
        for j in range(1, len(row) - 1):
            left, value, right = row[j - 1 : j + 2]
            if not (
                left.isalpha() and right.isalpha() and min(len(left), len(right)) >= 2
            ):
                continue
            if value and not (value.isdecimal() and len(value) <= 6):
                continue
            if not value and sum(r[j].isdecimal() for r in cells) < 2:
                continue
            pair = _context_pairs(pixels, *grid, i, j)
            if pair is None:
                continue
            box, a, b, upright = pair
            jobs.append((i, j, left, value, right, box, upright))
            crops.extend((a, b))
            if len(jobs) >= 64:
                break
        if len(jobs) >= 64:
            break
    if not crops:
        return
    try:
        results, _ = recognize(crops)
    except Exception:
        logging.getLogger(__name__).debug("Grid context OCR unavailable", exc_info=True)
        return
    if len(results) != len(crops):
        return
    sx, sy = points[0][-1] / grid[0][-1], points[1][-1] / grid[1][-1]
    for k, (i, j, left, value, right, box, upright) in enumerate(jobs):
        (a, ca), (b, cb) = results[2 * k : 2 * k + 2]
        if not all(isfinite(c) and c >= max(threshold, 0.7) for c in (ca, cb)):
            continue
        a, b = a.strip(), b.strip()
        if not a.startswith(left) or not b.endswith(right):
            continue
        text = a[len(left) :].strip()
        if (
            text != b[: -len(right)].strip()
            or not text.isdecimal()
            or len(text) > 6
            or text == value
        ):
            continue
        score = float(min(ca, cb))
        if value:
            line = source[by_cell[i, j]["line_id"]]
            line["context_candidate"] = text
            line["context_confidence"] = round(score, 4)
            # A recognizer may rotate a short crop even when its row is upright.
            # Re-read the original pixels without angle classification. Keep
            # the initial reading and expose conflicts to the reviewer.
            if score > line["confidence"]:
                try:
                    ((direct, confidence),), _ = recognize([upright])
                except Exception:
                    logging.getLogger(__name__).debug(
                        "Upright OCR unavailable", exc_info=True
                    )
                    continue
                if direct == text and isfinite(confidence) and confidence >= threshold:
                    line.update(
                        initial_text=value,
                        initial_confidence=line["confidence"],
                        recognition_method="upright_cell_context",
                        text=text,
                        confidence=round(float(min(score, confidence)), 4),
                    )
            continue
        lines.append(
            dict(
                line_id=f"ocr-cell-{i}-{j}",
                line_index=len(lines) + 1,
                text=text,
                confidence=round(score, 4),
                source_kind="pdf_ocr_fallback",
                recognition_method="cell_context",
                page_width=rendered.width * sx,
                page_height=rendered.height * sy,
                bbox=tuple(round(v * s, 4) for v, s in zip(box, (sx, sy, sx, sy))),
            )
        )
