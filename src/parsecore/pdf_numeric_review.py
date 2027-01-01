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


def review_numeric_lines(page, lines, recognize, threshold, *, document=None):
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
