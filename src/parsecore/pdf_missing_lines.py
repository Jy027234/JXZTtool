"""Detect an unaccounted-for text row between OCR lines on CID fallback pages."""

import logging
from math import ceil, floor

from .pdf_region_review import _overlaps, _reading

_LOGGER = logging.getLogger(__name__)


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
    if len(hits) == 2:
        # Retain neighbouring fragments only as a review hint. A joined
        # reading never has a verified single-line location.
        (a, left, ca), (b, right, cb) = sorted(hits, key=lambda hit: hit[0].x0)
        if (left.strip() and right.strip() and .90 <= min(ca, cb) <= max(ca, cb) <= 1
                and abs(a.x0 - rect.x0) <= h and abs(b.x1 - rect.x1) <= h
                and -h/4 <= b.x0 - a.x1 <= 2*h and b.width >= h
                and (a.width >= h or (a.width >= .15*h and len(left.strip()) <= 2
                                      and (a & rect).height >= .65*h))
                and all(abs(part.y0 - rect.y0) <= h/2 and abs(part.y1 - rect.y1) <= h/2
                        for part in (a, b))):
            return (left.strip() + " " + right.strip(), min(ca, cb), "split"), None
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


def _extended_band(source, box, dpi):
    """Follow a clipped row horizontally to a real whitespace boundary."""
    import numpy as np
    import pymupdf as pdf

    rect = pdf.Rect(box)
    h, scale = rect.height, dpi / 72
    clip = pdf.Rect(0, rect.y0-h, source.rect.width, rect.y1+h)
    pix = source.get_pixmap(clip=clip, dpi=dpi, colorspace=pdf.csRGB, alpha=False)
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
    ink = rgb.min(axis=2) < 160
    bounds = (rect * scale).irect
    x, right = bounds.x0 - pix.x, bounds.x1 - pix.x
    y, bottom = bounds.y0 - pix.y, bounds.y1 - pix.y
    top = end = (y + bottom)//2
    occupied = ink.any(axis=1)
    while top and occupied[top]:
        top -= 1
    while end < pix.height and occupied[end]:
        end += 1
    if (not top or end >= pix.height or not 8 <= end-top+1 <= 180
            or occupied[y:top].any() or occupied[end:bottom].any()
            or abs(top+1-y) > bounds.height/3 or abs(end-bottom) > bounds.height/3):
        return None
    cols = np.flatnonzero(ink[top:end].any(axis=0))
    groups = np.split(cols, np.where(np.diff(cols) > 2*(end-top))[0]+1)
    hits = [g for g in groups if len(g) and g[-1] >= x and g[0] < right]
    if len(hits) != 1:
        return None
    left, stop = int(hits[0][0])-2, int(hits[0][-1])+3
    if (left < 0 or stop > pix.width or stop-left > min(4096, 90*(end-top))
            or left > x+2 or stop < right-2 or (left >= x-1 and stop <= right+1)):
        return None
    area = ((pix.x+left)/scale, (pix.y+top+1)/scale, (pix.x+stop)/scale, (pix.y+end)/scale)
    return rgb[top:end+1, left:stop].copy(), area


def _extended_candidate(source, issue, engine, secondary, threshold, obstacles):
    """Review only. Agreement on clipped pixels cannot establish a row."""
    views = [_extended_band(source, issue["bbox"], dpi) for dpi in (180, 240)]
    if not all(views):
        return
    (first, a), (second, b) = views
    if any(abs(x-y) > 1 for x, y in zip(a, b)):
        return
    box = tuple(fn(v) for fn, v in zip((min, min, max, max), zip(issue["bbox"], a, b)))
    h = issue["bbox"][3] - issue["bbox"][1]
    if (box[2] > source.rect.width or box[3] > source.rect.height
            or issue["bbox"][1]-box[1] > h/2 or box[3]-issue["bbox"][3] > h/2):
        return
    issue.update(extended_bbox=box, extended_row_overlap=any(_overlaps(box, t) for t in obstacles),
                 page_width=source.rect.width, page_height=source.rect.height)
    primary, _ = engine.text_recognizer([first.copy(), second.copy()])
    alt = secondary.recognize([first, second])
    if len(primary) != 2 or len(alt) != 2:
        return
    readings = [*primary, *alt]
    if any(not isinstance(s, str) or not max(.90, threshold) <= float(c) <= 1 for s, c in readings):
        return
    text = primary[0][0].strip()
    if (sum(c.isalnum() for c in text) < 16 or alt[0][0].strip() != text
            or any(_agreement(text, reading) == "conflict" for reading in readings)):
        issue["line_detail"] = "extended_row_conflict"
        return
    issue.update(candidate=text, candidate_method="extended_row", line_detail="extended_row",
                 numeric_candidate=any(c.isnumeric() for c in text),
                 confidence=min(float(c) for _, c in readings),
                 extended_spacing_only=any(_agreement(text, v) == "spacing_only" for v in readings))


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
    if context and len(context) == 3 and context[2] == "split":
        issue["split_context_exact"] = bool(text and text == context[0])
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
                if secondary_error == "clipped_row":
                    try:
                        _extended_candidate(source, issue, engine, secondary, threshold,
                                            (*table_bboxes, *(row["bbox"] for row in (*lines, *recovered))))
                    except Exception:
                        pass  # Keep the original warning if optional evidence is missing.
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
            full, part = "".join(text.split()), "".join(context[0].split())
            if (located and not issue["context_aligned"] and len(full)/2 <= len(part) < len(full)
                    and (full.startswith(part) or full.endswith(part))):
                issue["partial_context"] = True
        if issue.get("split_context_exact") or issue.get("partial_context"):
            issue["line_detail"] = "split_context" if issue.get("split_context_exact") else "partial_context"
        elif secondary_error:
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


def _trace_rows(source):
    """Locate horizontal glyph runs by their drawing origins, ignoring the text mapping."""
    groups = {}
    for span in source.get_texttrace():
        size = span["size"]
        if (span["type"] != 0 or span["dir"] != (1, 0) or span["opacity"] != 1
                or not 5 <= size <= 30):
            continue
        for _, _, (x, y), _ in span["chars"]:
            groups.setdefault((round(y, 1), round(size, 1)), set()).add(x)
    for (y, h), xs in sorted(groups.items()):
        run = []
        for x in sorted(xs):
            if run and x - run[-1] > 1.5 * h:
                if len(run) >= 24:
                    yield run, y, h
                run = []
            run.append(x)
        if len(run) >= 24:
            yield run, y, h


def _trace_ink(source, run, y, h, dpi):
    """Find one isolated text-like band of visible ink at a proposed baseline."""
    import numpy as np
    import pymupdf as pdf

    scale = dpi / 72
    rect = pdf.Rect(run[0] - .4*h, y - 1.2*h, run[-1] + h, y + .5*h)
    if not source.rect.contains(rect):
        return None
    pix = source.get_pixmap(clip=rect, dpi=dpi, colorspace=pdf.csGRAY)
    ink = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width) < 160
    rows = ink.any(axis=1)
    start = stop = round((y - .35*h) * scale) - pix.y
    while start and rows[start]:
        start -= 1
    while stop < pix.height and rows[stop]:
        stop += 1
    if not start or stop == pix.height or not .45*h*scale <= stop-start-1 <= 1.1*h*scale:
        return None
    band = ink[start+1:stop]
    cols = np.flatnonzero(band.any(axis=0))
    left, right = int(cols[0]), int(cols[-1]) + 1
    if (left < 2 or right > pix.width-2 or (np.diff(cols) > 1).sum() < 12
            or np.diff(cols).max() > 1.5*h*scale
            or not .08 <= band[:, left:right].mean() <= .5
            or abs((pix.x+left)/scale - run[0]) > .5*h
            or (pix.x+right)/scale < run[-1] - .5*h):
        return None
    return ((pix.x+left-2)/scale, (pix.y+start+1)/scale,
            (pix.x+right+2)/scale, (pix.y+stop)/scale)


def find_unread_rows(document, page, lines, failures, table_bboxes):
    """Check missing Type3 rows even when neighbours are indented or also missing."""
    if document is None or not lines:
        return []
    width, height = page.width, page.height
    bounds = (0, 0, width, height)
    if (not 0 < width <= 1440 or not 0 < height <= 1440 or width * height > 900_000
            or any(tuple(getattr(page, k, None) or bounds) != bounds for k in ("bbox", "cropbox", "mediabox"))):
        return []
    pending = []
    try:
        source = document[page.page_number - 1]
        if (source.rotation or source.first_widget or source.first_annot
                or abs(source.rect.width - page.width) > .01
                or abs(source.rect.height - page.height) > .01
                or not any(font[2] == "Type3" for font in source.get_fonts())):
            return []
        covered = [*table_bboxes, *(row["bbox"] for row in lines),
                   *(item["bbox"] for item in failures if item.get("bbox")),
                   *(image["bbox"] for image in source.get_image_info())]
        for run, y, h in _trace_rows(source):
            core = (run[0], y-.6*h, run[-1], y)
            if run[-1]-run[0] < 12*h or any(_overlaps(core, b) for b in covered):
                continue
            a = _trace_ink(source, run, y, h, 144)
            if not a:
                continue
            b = _trace_ink(source, run, y, h, 216)
            if not b or any(abs(v-w) > 1 for v, w in zip(a, b)):
                continue
            if any(_overlaps(a, other) or _overlaps(b, other) for other in covered):
                continue
            pending.append(dict(bbox=a, reason="unrecovered_text", region_reason="missed_ocr_line",
                                detection_method="glyph_run_and_visible_ink"))
            covered.append(a)
    except Exception as exc:
        _LOGGER.debug("Glyph coverage check unavailable (%s)", type(exc).__name__)
    return pending


def read_trace_candidate(source, issue, engine, secondary, threshold):
    """Two tight crops can propose a reading. Context must still verify any insertion."""
    import numpy as np
    import pymupdf as pdf

    if secondary is None:
        return
    box = pdf.Rect(issue["bbox"])
    if box.width > 512 or box.height > 45 or box.width > 60*box.height:
        return
    try:
        crops = []
        for dpi in (216, 288):
            pix = source.get_pixmap(clip=box, dpi=dpi, colorspace=pdf.csRGB, alpha=False)
            crops.append(np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).copy())
        alt = secondary.recognize([im.copy() for im in crops])
        if len(alt) != 2 or not all(max(.95, threshold) <= score <= 1 for _, score in alt):
            return
        text = alt[0][0].strip()
        if alt[1][0].strip() != text or sum(c.isalnum() for c in text) < 16:
            return
        issue.update(candidate=text, candidate_dpi=[216, 288], candidate_method="trace_crop",
                     confidence=float(min(score for _, score in alt)), line_detail="secondary_unconfirmed",
                     numeric_candidate=any(c.isnumeric() for c in text))
        primary, _ = engine.text_recognizer(crops)
        if len(primary) != 2:
            return
        if any(t.strip() != text for t, _ in primary):
            issue["line_detail"] = "crop_conflict"
        elif all(max(.90, threshold) <= score <= 1 for _, score in primary):
            issue["confidence"] = min(issue["confidence"], float(min(score for _, score in primary)))
            issue["line_detail"] = "numeric_unverified" if issue["numeric_candidate"] else "context_unconfirmed"
    except Exception as exc:
        _LOGGER.debug("Glyph row reading unavailable (%s)", type(exc).__name__)
