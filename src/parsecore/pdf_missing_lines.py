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
            failure.update(candidate=first[0], confidence=min(first[1], second[1]),
                           candidate_dpi=[round(image.width * 72 / width) for image in (source, sharp)])
    return pending


def _agreement(candidate, reading):
    if not reading:
        return "unavailable"
    if candidate == reading[0]:
        return "exact"
    if "".join(candidate.split()) == "".join(reading[0].split()):
        return "spacing_only"
    return "conflict"


def _cross_read(source, box, engine, threshold):
    """Use a second renderer and re-detect the row with its neighbours visible."""
    import numpy as np
    import pymupdf as pdf

    rect = pdf.Rect(box)
    crop = source.get_pixmap(clip=rect, dpi=180, colorspace=pdf.csRGB, alpha=False)
    rgb = np.frombuffer(crop.samples, np.uint8).reshape(crop.height, crop.width, 3)
    # A tight horizontal crop could drop a leading or trailing character.
    clipped = (rgb[:, [0, -1]].min(axis=2) < 160).any()
    tight = None if clipped else _reading(engine.text_recognizer, rgb, threshold)
    reading, found = _context_read(source, box, lambda image: engine(image)[0])
    return tight, reading, found


def _context_read(source, box, detect):
    import numpy as np
    import pymupdf as pdf

    rect = pdf.Rect(box)
    h = rect.height
    context = source.get_pixmap(
        clip=rect + (-2*h, -4*h, 2*h, 4*h), dpi=240, colorspace=pdf.csRGB, alpha=False,
    )
    rgb = np.frombuffer(context.samples, np.uint8).reshape(context.height, context.width, 3)
    rows = detect(rgb.copy())
    hits = []
    for polygon, value, score in rows or ():
        x, y = np.min(polygon, axis=0)
        right, bottom = np.max(polygon, axis=0)
        found = pdf.Rect(x + context.x, y + context.y, right + context.x, bottom + context.y) * (72/240)
        if found.intersects(rect):
            hits.append((found, value, float(score)))
    # A neighbouring detector box can graze the edge. Preserve a unique
    # central disagreement for review, never as a verified location.
    ambiguous = len(hits) != 1
    if ambiguous:
        hits = [hit for hit in hits if hit[0].y0 < (rect.y0 + rect.y1)/2 < hit[0].y1]
    if len(hits) != 1:
        return None, None
    found, value, score = hits[0]
    # A partly shifted line can still explain a review conflict. Only the
    # tighter edge test below can corroborate the original source location.
    overlap = (found & rect).get_area()
    if overlap < .75 * rect.get_area() or overlap < .5 * found.get_area():
        return None, None
    # A weak disagreement is a useful review hint but never corroboration.
    reading = (value.strip(), score) if value.strip() and 0 <= score <= 1 else None
    return reading, None if ambiguous else tuple(found)


def _isolated_gap(source, box, dpi=180):
    """Follow the central ink band to white scanlines on an unmasked render."""
    import numpy as np
    import pymupdf as pdf

    rect = pdf.Rect(box)
    h = rect.height
    scale = dpi / 72
    pix = source.get_pixmap(clip=rect + (-2*h, -h, 2*h, h), dpi=dpi,
                            colorspace=pdf.csRGB, alpha=False)
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
    ink = rgb.min(axis=2) < 160
    bounds = (rect * scale).irect
    x, right = bounds.x0 - pix.x, bounds.x1 - pix.x
    y, bottom = bounds.y0 - pix.y, bounds.y1 - pix.y
    top = end = (y + bottom) // 2
    if not (0 < x < right < pix.width and 0 < y < bottom < pix.height and ink[top, x:right].any()):
        return None
    occupied = ink.any(axis=1)
    while top and occupied[top]:
        top -= 1
    while end < pix.height and occupied[end]:
        end += 1
    # Reject clipped ends, a continuation outside the gap, or a second row.
    if (not top or end == pix.height or ink[top:end, :x+1].any() or ink[top:end, right-1:].any()
            or occupied[y:top].any() or occupied[end:bottom].any()
            or abs(top+1 - y) > bounds.height/4 or abs(end - bottom) > bounds.height/4):
        return None
    # Retain the original position and include any ascenders/descenders missed
    # by the initial ink-density threshold. Exclude the two white padding rows.
    expanded = (box[0], min(box[1], (pix.y+top+1)/scale), box[2], max(box[3], (pix.y+end)/scale))
    return rgb[top:end+1, x:right], expanded


def _aligned(located, box):
    h = box[3] - box[1]
    return all(abs(a - edge) <= limit for a, edge, limit in zip(located, box, (h, h/2, h, h/2)))


def _second_pass(source, issue, engine, secondary, threshold):
    """Return two-model crop agreement and an independently located reading.

    A single strong reading can assist review but cannot authorize insertion.
    Never replace a candidate from the original renders to resolve a conflict.
    """
    box = issue["bbox"]
    minimum = max(.90, threshold)
    view = _isolated_gap(source, box)
    crop = alt = None
    if view is not None:
        pixels, box = view
        crop = _reading(engine.text_recognizer, pixels, minimum)
        alt = _reading(lambda images: (secondary.recognize(images), 0), pixels, minimum)
    context, located = _context_read(source, issue["bbox"], secondary)
    issue["secondary_located"] = located is not None
    if located is not None:
        issue["secondary_aligned"] = _aligned(located, box)
    if context:
        issue["secondary_low_confidence"] = context[1] < minimum
    if not issue.get("candidate"):
        proposal = crop or alt
        if not proposal and issue.get("secondary_aligned") and context and context[1] >= minimum:
            proposal = context
        if proposal and sum(c.isalnum() for c in proposal[0]) >= 16:
            issue.update(candidate=proposal[0], confidence=proposal[1],
                         candidate_method="gap_crop" if crop or alt else "secondary_context")
    text = issue.get("candidate")
    issue.update(secondary_agreement=_agreement(text, context) if text else "unavailable",
                 secondary_crop_agreement=_agreement(text, alt) if text else "unavailable")
    if not view:
        reason = "clipped_row"
    elif any(value and value[0] != text for value in (crop, alt, context)):
        reason = "secondary_conflict"
    elif not (crop and alt and context and issue.get("secondary_aligned") and context[1] >= minimum):
        reason = "secondary_unconfirmed"
    else:
        return box, located, min(crop[1], alt[1], context[1]), None
    return box, located, None, reason


def recover_missing_lines(page, missed, lines, engine, threshold, *, table_bboxes=(), document=None,
                          secondary=None):
    """Promote only exact, nonnumeric prose corroborated at the original gap.

    'missed' is the output of find_missing_lines on this page. Keep the
    original issue for any uncertainty, including a missing optional renderer.
    """
    from .ocr import RapidOcrEngineAdapter

    if not missed or document is None or not isinstance(engine, RapidOcrEngineAdapter):
        return [], []
    width, height = page.width, page.height
    bounds = (0, 0, width, height)
    if (not (0 < width <= 1440 and 0 < height <= 1440 and width * height <= 900_000)
            or any(tuple(getattr(page, k, None) or bounds) != bounds for k in ("bbox", "cropbox", "mediabox"))
            or not (secondary or any(t.get("candidate") for t in missed))):
        return [], []
    try:
        source = document[page.page_number - 1]
        if (source.rotation or source.first_widget or source.first_annot
                or abs(source.rect.width - width) > .01 or abs(source.rect.height - height) > .01):
            return [], []
        pictures = [i["bbox"] for i in source.get_image_info()]
    except Exception:
        return [], []

    evidence, recovered, pending = [], [], []
    for index, issue in enumerate(missed):
        pending.append(issue)
        text = issue.get("candidate")
        if index >= 2 or issue.get("region_reason") != "missed_ocr_line":
            continue
        if text and (not max(.90, threshold) <= issue.get("confidence", 0) <= 1
                     or len(set(issue.get("candidate_dpi", ()))) != 2):
            continue
        if not text and not secondary:
            continue
        box = issue["bbox"]
        x, y, r, b = box
        if (not (0 <= x < r <= width and 0 <= y < b <= height)
                or any(_overlaps(box, t) for t in table_bboxes)
                or any(_overlaps(box, row["bbox"]) for row in (*lines, *recovered))):
            continue
        original = bool(text)
        extra = {}
        secondary_error = None
        if secondary:
            try:
                box, found, score, secondary_error = _second_pass(source, issue, engine, secondary, threshold)
            except Exception:
                secondary_error = "secondary_unconfirmed"
            text = issue.get("candidate")
            if not text:
                issue["line_detail"] = secondary_error or "secondary_unconfirmed"
                continue
            if (any(_overlaps(box, t) for t in table_bboxes)
                    or any(_overlaps(box, row["bbox"]) for row in (*lines, *recovered))):
                secondary_error = "clipped_row"
            if not secondary_error:
                extra = dict(secondary_bbox=found, secondary_dpi=240, secondary_confidence=score)
        numeric = any(c.isnumeric() for c in text)
        minimum = max(.85, threshold)
        issue["numeric_candidate"] = numeric
        try:
            tight, context, located = _cross_read(source, issue["bbox"], engine, minimum)
        except Exception:
            issue["line_detail"] = "unverified_render"
            continue
        issue.update(context_located=located is not None, crop_agreement=_agreement(text, tight),
                     context_agreement=_agreement(text, context))
        if located is not None:
            issue["context_aligned"] = _aligned(located, issue["bbox"])
        if context:
            issue["context_low_confidence"] = context[1] < minimum
        if secondary_error:
            issue["line_detail"] = secondary_error
        elif located is None or not context:
            issue["line_detail"] = "context_unconfirmed"
        elif context[0] != text:
            issue["line_detail"] = "context_conflict"
        elif not issue["context_aligned"]:
            issue["line_detail"] = "context_misaligned"
        elif context[1] < minimum:
            issue["line_detail"] = "context_unconfirmed"
        elif not tight or tight[0] != text:
            issue["line_detail"] = "crop_conflict" if tight else "unverified_render"
            # A dense-row crop that demonstrably truncated vertical ink may
            # change spacing. Require both complete renditions and both
            # detectors to agree literally. Never excuse a character change.
            if (original or issue["crop_agreement"] != "spacing_only"
                    or not (box[1] < floor(y*2.5)/2.5 or box[3] > ceil(b*2.5)/2.5)):
                continue
            try:
                other = _isolated_gap(source, issue["bbox"], 240)
                if not other:
                    continue
                pixels, full = other
                first = _reading(engine.text_recognizer, pixels, max(.90, threshold))
                second = _reading(lambda images: (secondary.recognize(images), 0), pixels, max(.90, threshold))
                if not first or not second or first[0] != text or second[0] != text:
                    continue
                box = (x, min(box[1], full[1]), r, max(box[3], full[3]))
                if (any(_overlaps(box, t) for t in table_bboxes)
                        or any(_overlaps(box, row["bbox"]) for row in (*lines, *recovered))):
                    continue
                extra.update(crop_clipped=True, crop_agreement="spacing_only", full_crop_dpi=[180, 240],
                             secondary_confidence=min(extra["secondary_confidence"], first[1], second[1]))
            except Exception:
                continue
            issue.pop("line_detail")
        if issue.get("line_detail"):
            continue
        if numeric:
            issue["line_detail"] = "numeric_unverified"
        elif any(_overlaps(box, picture) for picture in pictures):
            issue["line_detail"] = "image_overlap"
        elif (len(text.split()) < 3 or sum(c.isalpha() for c in text) < 16
              or not all(c.isalpha() or c in " ,.-()" for c in text)):
            issue["line_detail"] = "non_prose"
        elif "".join(text.split()) in "".join("".join(row.get("text", "").split()) for row in (*lines, *recovered)):
            issue["line_detail"] = "duplicate_text"
        else:
            score = min(issue["confidence"], tight[1] if original else 1, context[1],
                        extra.get("secondary_confidence", 1))
            recovered.append(dict(text=text, confidence=score, bbox=tuple(box), page_width=width,
                                  page_height=height, source_kind="pdf_ocr_fallback", region_retry=True))
            evidence.append(dict(bbox=box, reason="recovered_text", region_reason="missed_ocr_line",
                                 confidence=score, candidate_dpi=issue.get("candidate_dpi", [180]),
                                 verification_method=("dual_ocr_gap_and_context_exact" if extra
                                                      else "mupdf_crop_and_context_exact"),
                                 crop_dpi=180, verification_dpi=240, context_bbox=located, **extra))
            pending.pop()
    missed[:] = pending
    return evidence, recovered
