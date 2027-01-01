"""Detect an unaccounted-for text row between OCR lines on CID fallback pages."""

from math import ceil, floor

from .pdf_region_review import _overlaps, _reading


def _line_band(image, gap, line_height, sx, sy):
    """Require one separated, long band of ink with repeated character gaps."""
    import numpy as np

    x = max(0, floor(gap[0] * sx))
    y = max(0, ceil(gap[1] * sy))
    right = min(image.width, ceil(gap[2] * sx))
    bottom = min(image.height, floor(gap[3] * sy))
    if right <= x or bottom <= y:
        return None
    ink = np.asarray(image.crop((x, y, right, bottom)).convert("L")) < 160
    rows = np.flatnonzero(ink.mean(axis=1) >= 0.04)
    if not len(rows) or rows[0] == 0 or rows[-1] == len(ink) - 1:
        return None
    top, end = int(rows[0]), int(rows[-1]) + 1
    h = end - top
    if h != len(rows) or not 0.36 * line_height * sy <= h <= 1.05 * line_height * sy:
        return None
    band = ink[top:end]
    columns = np.flatnonzero(band.any(axis=0))
    spaces = np.diff(columns)
    left, stop = int(columns[0]), int(columns[-1]) + 1
    if (
        stop - left < 12 * line_height * sx
        or (spaces > 1).sum() < 16
        or spaces.max() > 2 * h + 2  # Allow one rounded pixel at each edge.
        or not 0.08 <= band[:, left:stop].mean() <= 0.48
    ):
        return None
    pad = min(top, len(ink) - end, ceil(h * 0.25))
    return (
        max(0, x + left - 2) / sx,
        (y + top - pad) / sy,
        min(image.width, x + stop + 2) / sx,
        (y + end + pad) / sy,
    )


def _read_line(image, page, box, recognize, threshold):
    import numpy as np

    sx, sy = image.width / page.width, image.height / page.height
    crop = image.crop(tuple(round(v * scale) for v, scale in zip(box, (sx, sy, sx, sy))))
    return _reading(recognize, np.asarray(crop.convert("RGB")), max(0.90, threshold))


def find_missing_lines(page, rendered, lines, recognizer, threshold, *, table_bboxes=()):
    """Flag gaps for review only. Call on table-masked, whole-page CID fallback."""
    if not lines or rendered is None or not callable(recognizer):
        return []
    width, height = page.width, page.height
    if not (0 < width <= 1440 and 0 < height <= 1440 and width * height <= 900000):
        return []
    sx, sy = rendered.width / width, rendered.height / height
    boxes = sorted((line["bbox"] for line in lines), key=lambda b: b[1])
    pending = []
    sharp = None
    detail = None
    for upper, lower in zip(boxes, boxes[1:]):
        x, top, right, bottom = upper
        h = bottom - top
        if not (
            5 <= h <= 30
            and right - x >= 12 * h
            and lower[2] - lower[0] >= 3 * h
            and abs(lower[0] - x) <= 3 * h
            and 0.6 * h <= lower[3] - lower[1] <= 1.5 * h
            and 0.8 * h <= lower[1] - bottom <= 1.9 * h
        ):
            continue
        gap = (x - h, bottom, right + 5 * h, lower[1])
        box = _line_band(rendered, gap, h, sx, sy)
        if not box or any(_overlaps(box, existing) for existing in boxes) or any(
            _overlaps(box, table) for table in table_bboxes
        ):
            continue
        failure = dict(bbox=box, reason="unrecovered_text", region_reason="missed_ocr_line")
        pending.append(failure)
        if len(pending) > 2:
            continue
        # At low DPI a one-pixel shift can change the OCR result. Re-locate
        # only the flagged gap at 144 dpi before seeking independent agreement.
        source = rendered
        if sx < 1.9:
            try:
                if detail is None:
                    detail = page.to_image(resolution=144).original
                refined = _line_band(detail, gap, h, detail.width / width, detail.height / height)
            except Exception:
                continue
            if not refined or not _overlaps(refined, box) or any(
                _overlaps(refined, other) for other in (*boxes, *table_bboxes)
            ):
                continue
            source, box = detail, refined
            failure["bbox"] = box
        first = _read_line(source, page, box, recognizer, threshold)
        if not first or sum(c.isalnum() for c in first[0]) < 16:
            continue
        try:
            if sharp is None:
                dpi = 216 if sx < 2.75 else 144
                sharp = page.to_image(resolution=dpi).original
            if sharp.size == source.size:
                continue
            second = _read_line(sharp, page, box, recognizer, threshold)
        except Exception:
            continue
        if second and first[0] == second[0]:
            failure.update(candidate=first[0], confidence=min(first[1], second[1]))
    return pending
