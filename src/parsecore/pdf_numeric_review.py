"""Compare dense numeric OCR lines with a second rendering and painted PDF text."""

from .pdf_ocr_conflicts import _compact, _read_pair
from .quality import _is_numeric_heavy, _VERY_SHORT_LEN


def _digits(text):
    return "".join(c for c in text if c.isdigit())


def _mark_disagreement(line, text, readings):
    """One aligned substitution is a reason to inspect, never a correction."""
    if not readings:
        return
    alternates = readings.keys() - {text, "", None}
    if len(alternates) != 1:
        return
    other = alternates.pop()
    if (len(text) == len(other) and _digits(text) != _digits(other)
            and sum(a != b for a, b in zip(text, other)) == 1):
        line.update(review_reason="ocr_numeric_conflict", review_candidate=readings[other])


def _verified(page, source, line, pdf):
    """Require agreement at the same glyph origins, with no other paint in the crop."""
    candidate = line["review_candidate"]
    box = pdf.Rect(line["bbox"])
    margin = .2 * box.height
    padded = box + (-margin, -margin, margin, margin)
    if (not candidate or not candidate.isascii() or not candidate.isprintable()
            or not _digits(candidate) or _digits(candidate) == _digits(line["text"])
            or not source.rect.contains(padded) or source.first_widget or source.first_annot):
        return False
    chars = [ch for ch in page.chars if padded.intersects(
        pdf.Rect(ch["x0"], ch["top"], ch["x1"], ch["bottom"]))]
    if "".join(ch["text"] for ch in chars).strip() != candidate:
        return False
    ink = [ch for ch in chars if ch["text"].strip()]
    if (not ink or any(not ch["upright"] or len(ch["text"]) != 1 or not box.contains(
            pdf.Rect(ch["x0"], ch["top"], ch["x1"], ch["bottom"])) for ch in ink)
            or any(abs(ch["bottom"] - ink[0]["bottom"]) > .2 for ch in ink)
            or any(b["x0"] < a["x1"] - .2 for a, b in zip(ink, ink[1:]))):
        return False
    if any(kind != "fill-text" and box.intersects(pdf.Rect(rect))
           for kind, rect in source.get_bboxlog()):
        return False

    # Reject an invisible or displaced OCR layer, including a conflicting
    # accessibility string. Preserve all punctuation, signs and case.
    for clip in (box, padded):
        for flags in (pdf.TEXTFLAGS_TEXT, pdf.TEXTFLAGS_TEXT | pdf.TEXT_IGNORE_ACTUALTEXT):
            value = source.get_text("text", clip=clip, flags=flags)
            if value.strip() != candidate:
                return False
    painted = []
    for span in source.get_texttrace():
        if not box.intersects(pdf.Rect(span["bbox"])):
            continue
        if (span["type"] != 0 or span["opacity"] != 1 or span["dir"] != (1, 0)
                or span["color"] in ((1,), (1, 1, 1), 1)):
            return False
        for code, _, origin, bounds in span["chars"]:
            if box.intersects(pdf.Rect(bounds)) and not chr(code).isspace():
                painted.append((chr(code), origin))
    return len(ink) == len(painted) and all(
        ch["text"] == value and abs(ch["matrix"][-2] - x) <= .1
        and abs(page.height - ch["matrix"][-1] - y) <= .1
        for ch, (value, (x, y)) in zip(ink, painted)
    )


def _compare(source, box, line, recognize, threshold, pdf):
    images = []
    for pad in (0, .2 * box.height):
        clip = (box + (-pad, -pad, pad, pad)) & source.rect
        pix = source.get_pixmap(clip=clip, dpi=300, alpha=False, colorspace=pdf.csRGB)
        images.append(pix.pil_image())
    readings = _read_pair(recognize, images, threshold)
    _mark_disagreement(line, _compact(line["text"]), readings)


def _glyph_context(image, count, index, origin, scale):
    """Return a short context and the same crop with just the disputed ink erased."""
    import cv2
    import numpy as np

    # Require the same number of distinct, unclipped bands in the dark
    # cores and the midtones. Preserve the pixmap origin (rounded outwards
    # by MuPDF) when mapping ink coordinates back into PDF points.
    dark = image.max(axis=2)
    bounds = []
    for cut in (96, 128):
        ink = dark < cut
        if ink[[0, -1], :].any() or ink[:, [0, -1]].any():
            return None
        edges = np.flatnonzero(np.diff(np.r_[False, ink.any(axis=0), False]))
        if len(edges) != 2 * count:
            return None
        bands = edges.reshape(-1, 2)
        a, b = bands[index]
        rows = np.flatnonzero(ink[:, a:b].any(axis=1))
        bounds.append((np.array([a, rows[0], b, rows[-1] + 1]) + origin) / scale)
    # Keep the original adaptive crop for the masked read when it follows
    # the same bands. Faint connecting ink may otherwise merge two glyphs.
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    _, adaptive = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    edges = np.flatnonzero(np.diff(np.r_[False, adaptive.any(axis=0), False]))
    if (len(edges) == 2 * count and not adaptive[[0, -1], :].any()
            and not adaptive[:, [0, -1]].any()
            and np.max(np.abs(edges.reshape(-1, 2) - bands)) <= 2):
        bands = edges.reshape(-1, 2)
        a, b = bands[index]
    start = bands[max(0, index - 2), 0]
    end = bands[min(count - 1, index + 2), 1]
    pad = max(1, len(image) // 10)
    local = np.pad(image[:, start:end], ((0, 0), (pad, pad), (0, 0)), constant_values=255)
    masked = local.copy()
    masked[:, pad + a - start:pad + b - start] = 255
    return local, masked, bounds


def _focus_box(views):
    """Show only a stable target, never an interpolated character position."""
    import numpy as np

    boxes = np.array([box for _, _, pair in views for box in pair])
    first, last = boxes.min(axis=0), boxes.max(axis=0)
    size = last[2:] - first[:2]
    overlap = first[2:] - last[:2]
    # A thin vertical stroke may span just two pixels at 216 dpi. Require
    # shared ink extent in both axes and at most half a point of edge drift.
    if (size < .5).any() or (overlap < .30 * size).any() or (last - first > .50).any():
        return None
    return [*first[:2].tolist(), *last[2:].tolist()]


def _strong_reads(secondary, images, threshold):
    reads = secondary.recognize(images)
    if len(reads) != len(images):
        return []
    values = []
    for text, score in reads:
        if not isinstance(text, str) or not max(.90, threshold) <= score <= 1 or not text.strip():
            return []
        values.append("".join(text.split()))
    return values


def _independent_evidence(source, line, secondary, threshold, pdf):
    """Record independent support or sensitivity to context, without choosing a reading."""
    import numpy as np

    box = pdf.Rect(line["bbox"])
    if not (source.rect.contains(box) and 2 <= box.height <= 60
            and 1 <= box.width <= min(480, 40 * box.height)):
        return
    original = "".join(line["text"].split())
    candidate = "".join(line["review_candidate"].split())
    if not original or not candidate or _digits(original) == _digits(candidate):
        return
    changes = [i for i, (a, b) in enumerate(zip(original, candidate)) if a != b]
    single = len(original) == len(candidate) and len(changes) == 1
    if single:
        index = changes[0]
        offsets = [i for i, c in enumerate(line["text"]) if not c.isspace()]
        line["numeric_character_index"] = offsets[index]
    line["numeric_evidence"] = "secondary_inconclusive"
    line["numeric_detail"] = "line_unconfirmed" if single else "multiple_edits"
    images, views = [], []
    for dpi in (216, 288, 360):
        pix = source.get_pixmap(clip=box, dpi=dpi, alpha=False, colorspace=pdf.csRGB)
        image = np.asarray(pix.pil_image())
        images.append(image)
        if single and original.isascii() and candidate.isascii():
            view = _glyph_context(image, len(original), index, (pix.x, pix.y) * 2, dpi / 72)
            if view is not None:
                views.append(view)
    if len(views) == len(images):
        focus = _focus_box(views)
        if focus and box.contains(pdf.Rect(focus)):
            line["review_bbox"] = focus
    full = _strong_reads(secondary, images, threshold)
    if not full or len(set(full)) != 1 or full[0] not in (original, candidate):
        return
    side = "original" if full[0] == original else "candidate"
    line["numeric_evidence"] = f"secondary_{side}_line"
    if not single:
        return
    if "review_bbox" not in line or len(original) <= 5:
        line["numeric_detail"] = "glyph_unaligned"
        return

    line["numeric_detail"] = "mask_unconfirmed"
    probes = [crop for local, masked, _ in views[:2] for crop in (local, masked)]
    context = _strong_reads(secondary, probes, threshold)
    if not context:
        return
    start, end = max(0, index - 2), index + 3
    missing = original[start:index] + original[index + 1:end]
    if context[1] != missing or context[3] != missing:
        return
    if context[0] == context[2] == full[0][start:end]:
        line["numeric_evidence"] = f"secondary_{side}_glyph"
        line["numeric_detail"] = "glyph_supported"
    else:
        line["numeric_evidence"] = "secondary_context_conflict"
        other = candidate if side == "original" else original
        if context[0] == context[2] == other[start:end]:
            line["numeric_detail"] = "original_to_candidate" if side == "original" else "candidate_to_original"
        else:
            line["numeric_detail"] = "local_disagreement"


def review_numeric_lines(page, lines, recognize, threshold, *, document=None, secondary=None):
    """Mark extra disagreements and flag native evidence for the parser to reconcile."""
    if document is None or any("_scan_grid" in row or "row_index" in row for row in lines):
        return
    try:
        import pymupdf as pdf

        source = document[page.page_number - 1]
        if (source.rotation or tuple(page.bbox[:2]) != (0, 0)
                or abs(source.rect.width - page.width) > .01
                or abs(source.rect.height - page.height) > .01):
            return
    except Exception:
        return
    jobs = []
    for line in lines:
        if line.get("source_kind") != "pdf_ocr_fallback":
            continue
        reason = line.get("review_reason")
        if reason == "ocr_numeric_conflict":
            line.pop("review_bbox", None)
            line.pop("numeric_detail", None)
            line.pop("numeric_evidence", None)
            line.pop("numeric_character_index", None)
            line.pop("numeric_native_verified", None)
            try:
                if _verified(page, source, line, pdf):
                    line["numeric_native_verified"] = True
            except Exception:
                pass  # Keep the existing review on incomplete PDF evidence.
            continue
        text = _compact(line.get("text") or "")
        score = line.get("confidence")
        if (reason or not callable(recognize) or not isinstance(score, (float, int))
                or not 0 <= score < .90 or len(text) < _VERY_SHORT_LEN or not _is_numeric_heavy(text)):
            continue
        try:
            box = pdf.Rect(line["bbox"])
            if (source.rect.contains(box) and 2 <= box.height <= 60
                    and 1 <= box.width <= min(480, 40 * box.height)):
                jobs.append((score, box, line))
        except Exception:
            continue
    for _, box, line in sorted(jobs, key=lambda t: t[0])[:4]:
        try:
            _compare(source, box, line, recognize, threshold, pdf)
        except Exception:
            continue
    if secondary is None:
        return
    pending = [line for line in lines if line.get("source_kind") == "pdf_ocr_fallback"
               and line.get("review_reason") == "ocr_numeric_conflict"
               and not line.get("numeric_native_verified")]
    for line in pending[:8]:
        try:
            _independent_evidence(source, line, secondary, threshold, pdf)
        except Exception:
            continue  # Neither missing nor malformed evidence can settle a conflict.
