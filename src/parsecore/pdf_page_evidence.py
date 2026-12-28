"""Optional PDF observations in displayed points, independent of body reading order."""

from math import isfinite


def _visible_fields(page, pdf):
    excluded = pdf.PDF_ANNOT_IS_INVISIBLE | pdf.PDF_ANNOT_IS_HIDDEN | pdf.PDF_ANNOT_IS_NO_VIEW
    for widget in page.widgets(types=[pdf.PDF_WIDGET_TYPE_TEXT]):
        if widget.field_flags & pdf.PDF_TX_FIELD_IS_PASSWORD:
            continue
        kind, flags = page.parent.xref_get_key(widget.xref, "F")
        if kind != "null" and int(flags) & excluded:
            continue
        rect = (widget.rect * page.rotation_matrix) & page.rect
        if rect.is_empty or not (widget.field_value or "").strip():
            continue
        yield {"name": widget.field_name or "", "text": widget.field_value, "bbox": list(rect)}


def _page_lines(page, pdf, recognize):
    """Overlap two bands so lines crossing the midpoint have context on either side."""
    import numpy as np

    width, height = page.rect.width, page.rect.height
    lines = []
    for top, bottom in ((0, height * .55), (height * .45, height)):
        clip = pdf.Rect(0, top, width, bottom)
        pix = page.get_pixmap(dpi=144, clip=clip, annots=False)
        image = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        band = recognize(image, width, clip.height)
        if len(band) > 1000:
            return band
        upper_count = len(lines)
        for token in band:
            x0, y0, x1, y1 = token["bbox"]
            box = [x0, y0 + top, x1, y1 + top]
            # Keep the observation furthest from the crop edge. Preserve
            # unpaired detections in the overlap even if the other crop missed it.
            if top and box[1] < height * .55:
                for i in range(upper_count):
                    a, b, c, d = lines[i]["bbox"]
                    if (min(box[3], d) - max(box[1], b) > .6 * max(d-b, y1-y0)
                            and min(c, x1) - max(a, x0) > .6 * max(c-a, x1-x0)):
                        if b + d > height:
                            lines[i] = dict(token, bbox=box)
                        break
                else:
                    lines.append(dict(token, bbox=box))
            else:
                lines.append(dict(token, bbox=box))
    return lines


def extract_pdf_pages(file_path, *, ocr_requested=False, recognize=None):
    """Capture the complete page sequence. Never publish partial evidence on failure."""
    if ocr_requested and recognize is None:
        return {"pages": [], "error": "local_ocr_unavailable"}
    try:
        import pymupdf as pdf
    except ImportError:
        return {"pages": [], "error": "pymupdf_unavailable"}

    pages = []
    try:
        with pdf.open(file_path) as document:
            page_count = len(document)
            for index in range(page_count):
                page = document[index]
                width, height = page.rect.width, page.rect.height
                if not (0 < width <= 2400 and 0 < height <= 2400 and width * height <= 2_000_000):
                    return {"pages": [], "error": "unsupported_page_size"}
                # Plain get_text("words") also reads widget appearances. A display
                # list excludes those annotations and already applies /Rotate.
                display = page.get_displaylist(annots=False)
                native = pdf.TextPage(display.get_textpage()).extractWORDS()
                if len(native) > 5000:
                    return {"pages": [], "error": "page_evidence_truncated"}
                words = [{"text": word[4], "bbox": list(word[:4])} for word in native]
                widgets = list(_visible_fields(page, pdf))
                ocr = _page_lines(page, pdf, recognize) if ocr_requested else []
                if (len(widgets) > 512 or len(ocr) > 1000
                        or sum(len(v["text"]) + len(v.get("name", ""))
                               for channel in (words, widgets, ocr) for v in channel) > 100_000):
                    return {"pages": [], "error": "page_evidence_truncated"}
                if any(not all(isfinite(x) for x in v["bbox"]) or not isfinite(v.get("confidence", 1))
                       for channel in (words, widgets, ocr) for v in channel):
                    return {"pages": [], "error": "invalid_page_evidence"}
                pages.append({
                    "page": index + 1, "width": width, "height": height, "rotation": page.rotation,
                    "coordinate_system": "display_pt_top_left", "words": words,
                    "widgets": widgets, "ocr": ocr,
                })
    except Exception:
        return {"pages": [], "error": "page_evidence_failed"}
    return ({"pages": pages, "page_count": page_count, "ocr_enabled": ocr_requested}
            if pages else {"pages": [], "error": "empty_document"})
