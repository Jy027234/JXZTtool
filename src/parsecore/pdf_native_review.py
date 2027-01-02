"""Cross-check native table text against PDF clipping and accessibility text."""

from collections import Counter
from contextlib import contextmanager
from itertools import groupby
import logging
import unicodedata

_LOGGER = logging.getLogger(__name__)


@contextmanager
def native_review_document(file_path):
    """Share the optional PDF reader within one layout pass."""
    try:
        import pymupdf as pdf

        document = pdf.open(file_path)
    except ImportError:
        yield None
        return
    except Exception as exc:
        _LOGGER.warning("Native table comparison unavailable (%s)", type(exc).__name__)
        yield None
        return
    with document:
        yield document


def _glyphs(page, flags):
    # Both clipping passes ignore ActualText. A separate review-only pass can
    # compare it to the painted glyphs but must never drive a replacement.
    result = []
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        for line in block.get("lines", ()):
            if tuple(line["dir"]) != (1, 0):
                return None
            for span in line["spans"]:
                for char in span["chars"]:
                    x0, top, x1, bottom = char["bbox"]
                    result.append(dict(
                        text=char["c"], x0=x0, x1=x1, top=top, bottom=bottom,
                        doctop=top, upright=True, size=span["size"], origin=char["origin"],
                    ))
    return result


def _inside(chars, box):
    x0, top, x1, bottom = box
    return [
        c for c in chars
        if x0 <= (c["x0"] + c["x1"]) / 2 < x1
        and top <= (c["top"] + c["bottom"]) / 2 < bottom
    ]


def _compact(text):
    return "".join(text.split())


def _identity(chars):
    return Counter((tuple(c["origin"]), c["text"]) for c in chars if c["text"].strip())


def _leader(text):
    # A repeated punctuation leader may be advanced at different widths by
    # different readers. Do not generalize this to digits, letters or symbols.
    return {c for c, group in groupby(text)
            if unicodedata.category(c) == "Po" and len(list(group)) >= 8}


def _leader_drift(native, original, native_chars, inside):
    if native == original:
        return False
    leaders = _leader(native) | _leader(original)
    if len(leaders) != 1:
        return False
    leader = leaders.pop()
    if native.replace(leader, "") != original.replace(leader, ""):
        return False
    # Never move decimal punctuation inside a numeric token.
    for text in (native, original):
        if any(c == leader and text[i - 1].isdigit() and text[i + 1].isdigit()
               for i, c in enumerate(text[1:-1], start=1)):
            return False
    # Several consecutive characters overlap by at least a quarter of
    # their width. A difference of punctuation alone is insufficient.
    for chars in (native_chars, inside):
        marks = sorted((c["top"], c["x0"], c["x1"]) for c in chars if c["text"] == leader)
        run = 0
        for (y, x, end), (top, start, _) in zip(marks, marks[1:]):
            run = run + 1 if abs(top - y) < .1 and 0 < start - x < .75 * (end - x) else 0
            if run >= 4:
                return True
    return False


def _superscript_digit(c):
    return c.isdigit() and unicodedata.decomposition(c).startswith("<super>")


def _symbol_conflicts(value, inside, retained, actual):
    """Locate contradictory ActualText without normalizing genuine exponents."""
    offsets = [i for i, c in enumerate(value) if not c.isspace()]
    glyphs = [g for g in inside if g["text"].strip()]
    if (len(glyphs) != len(offsets)
            or any(value[i] != g["text"] for i, g in zip(offsets, glyphs))):
        return []
    # A replacement span can cover several glyphs. Require unambiguous
    # one-to-one placement, including any repeated symbols in the same cell.
    alternatives = [g for g in actual if g["text"].strip()]
    painted = [g for g in retained if g["text"].strip()]
    if [g["origin"] for g in painted] != [g["origin"] for g in alternatives]:
        return []
    counts = Counter(g["origin"] for g in glyphs)
    by_origin = {g["origin"]: g["text"] for g in alternatives}
    conflicts = []
    for i, glyph in zip(offsets, glyphs):
        origin = glyph["origin"]
        candidate = by_origin.get(origin, "")
        if (_superscript_digit(value[i]) and counts[origin] == 1
                and len(candidate) == 1 and candidate != "\ufffd"
                and unicodedata.category(candidate)[0] in ("P", "S")):
            conflicts.append({
                "char_index": i, "original": value[i], "candidate": candidate,
                "bbox": [glyph[k] for k in ("x0", "top", "x1", "bottom")],
            })
    return conflicts


def _compare(boxes, cells, full, visible, native_chars, *, actual=None, check_clipping=True):
    from pdfplumber.utils import extract_text

    candidates = []
    notes = []
    for i, row in enumerate(boxes):
        for j, box in enumerate(row):
            value = cells[i][j] or ""
            check_symbol = actual is not None and any(map(_superscript_digit, value))
            if box is None or not (check_symbol or check_clipping):
                continue
            inside = _inside(full, box)
            retained = _inside(visible, box)
            before, after = _identity(inside), _identity(retained)
            if not after <= before:
                continue
            if check_symbol:
                conflicts = _symbol_conflicts(value, inside, retained, _inside(actual, box))
                if conflicts:
                    notes.append({
                        "row_index": i, "col_index": j, "status": "needs_review",
                        "reason": "superscript_symbol_conflict", "candidate_source": "ActualText",
                        "glyph_conflicts": conflicts, "bbox": list(box),
                    })
                    continue
            if not check_clipping:
                continue
            text = extract_text(retained)
            native = _compact(value)
            if native == _compact(text):
                continue
            original = _compact(extract_text(inside))
            combined = native + original + text
            if "(cid:" in combined or any(
                unicodedata.category(c) == "Co" or c == "\ufffd" for c in combined
            ):
                continue
            if after < before and native == original:
                status = "clip_applied"
            elif _leader_drift(native, original, _inside(native_chars, box), inside):
                status = "leader_repositioned"
            elif after < before:
                status = "needs_review"
            else:
                continue
            candidates.append((i, j, text, status))

    for i, j, text, status in candidates:
        if status != "needs_review":
            cells[i][j] = text
        notes.append({"row_index": i, "col_index": j, "status": status})
    return notes


def review_native_cells(document, page, boxes, cells):
    """Change only existing aligned cells, and only on proven clipping differences."""
    if document is None or not cells:
        return []
    try:
        import pymupdf as pdf

        source = document[page.page_number - 1]
        if (source.rotation or source.first_widget or source.first_annot
                or tuple(page.bbox[:2]) != (0, 0)
                or abs(source.rect.width - page.width) > .01
                or abs(source.rect.height - page.height) > .01):
            return []
        flags = (pdf.TEXTFLAGS_RAWDICT | pdf.TEXT_IGNORE_ACTUALTEXT) & ~pdf.TEXT_PRESERVE_IMAGES
        full = _glyphs(source, flags & ~pdf.TEXT_CLIP)
        visible = _glyphs(source, flags | pdf.TEXT_CLIP)
        if not full or visible is None:
            return []
        actual = None
        if any(_superscript_digit(c) for row in cells for value in row for c in value or ""):
            actual = _glyphs(source, (flags | pdf.TEXT_CLIP) & ~pdf.TEXT_IGNORE_ACTUALTEXT)
        clipped = _identity(visible) < _identity(full)
        if not clipped and (not actual or actual == visible):
            return []
        return _compare(boxes, cells, full, visible, page.chars,
                        actual=actual, check_clipping=clipped)
    except Exception as exc:
        _LOGGER.warning("Native table comparison skipped on page %s (%s)",
                        page.page_number, type(exc).__name__)
        return []


def corroborated_native_page(document, page, text, *, separate_images=False):
    """Check the visible native glyphs before trusting a mixed-script body.

    Use an independent reader and compare origins, not the readers' chosen
    reading orders. Do not let a clipped, scanned or hidden layer opt out.
    """
    if document is None or not text or "(cid:" in text or "\ufffd" in text:
        return False
    try:
        import pymupdf as pdf

        source = document[page.page_number - 1]
        area_limit = (.65 if separate_images else .08) * source.rect.get_area()
        if (source.rotation or source.first_widget or source.first_annot
                or tuple(page.bbox[:2]) != (0, 0)
                or abs(source.rect.width - page.width) > .01
                or abs(source.rect.height - page.height) > .01
                or any(i["width"] * i["height"] > area_limit for i in page.images)):
            return False
        images = [pdf.Rect(bounds) for kind, bounds in source.get_bboxlog() if kind == "fill-image"]
        if (len(images) > 32 or sum(r.get_area() for r in images) > area_limit
                or len(page.chars) > 10000):
            return False
        if separate_images:
            # Only use this mode while retaining the OCR of each insert.
            boxes = [pdf.Rect(i["x0"], i["top"], i["x1"], i["bottom"]) for i in page.images]
            if not boxes or len(boxes) != len(images):
                return False
            for image in images:
                hits = [b for b in boxes if max(abs(x - y) for x, y in zip(b, image)) <= .1]
                if len(hits) != 1:
                    return False
                boxes.remove(hits[0])
        if any(t["type"] not in (0, 1) or t["opacity"] != 1 or t["color"] in ((1,), (1, 1, 1), 1)
               for t in source.get_texttrace()):
            return False
        flags = (pdf.TEXTFLAGS_RAWDICT | pdf.TEXT_CLIP) & ~pdf.TEXT_PRESERVE_IMAGES
        actual = _glyphs(source, flags)
        painted = _glyphs(source, flags | pdf.TEXT_IGNORE_ACTUALTEXT)
        if not painted or not actual or _identity(painted) != _identity(actual):
            return False
        # PDFMiner uses bottom-up coordinates, MuPDF uses top-down. Index
        # individual characters to avoid matching repeated words by text.
        origins = {}
        for glyph in painted:
            if glyph["text"].strip():
                origins.setdefault(glyph["text"], []).append(glyph["origin"])
        if Counter(_compact(text)) != Counter({k: len(v) for k, v in origins.items()}):
            return False
        for char in page.chars:
            value = char["text"]
            if not value.strip():
                continue
            if (not char["upright"] or len(value) != 1 or unicodedata.category(value).startswith("C")
                    or char["x0"] < 0 or char["x1"] > page.width
                    or char["top"] < 0 or char["bottom"] > page.height):
                return False
            if images:
                center = pdf.Point((char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2)
                if any(center in r for r in images):
                    return False
            x, y = char["matrix"][-2:]
            candidates = origins.get(value, [])
            hits = [i for i, (left, top) in enumerate(candidates)
                    if abs(left - x) <= .1 and abs(page.height - y - top) <= .1]
            if len(hits) != 1:
                return False
            candidates.pop(hits[0])
        return not any(origins.values())
    except Exception as exc:
        _LOGGER.debug("Native page comparison unavailable (%s)", type(exc).__name__)
        return False


def review_clipped_body(document, page, body, boxes, text):
    """Exclude an isolated, fully clipped letter between native table regions.

    A PDF text operation can fall outside its active clip. Require agreement
    on the original and the retained reading and a blank glyph rectangle in
    two renderers. Never rewrite numeric data or an ambiguous text layer.
    """
    if document is None or not text or not boxes:
        return body, None
    try:
        import pymupdf as pdf
        from pdfplumber.utils import extract_text

        source = document[page.page_number - 1]
        if (source.rotation or source.first_widget or source.first_annot
                or tuple(page.bbox[:2]) != (0, 0) or page.width * page.height * 16 > 16_000_000
                or abs(source.rect.width - page.width) > .01
                or abs(source.rect.height - page.height) > .01
                or len(page.chars) > 10000 or "(cid:" in text or "\ufffd" in text):
            return body, None

        def outside_tables(flags):
            glyphs = _glyphs(source, flags)
            if not glyphs:
                return []
            return [g for g in glyphs if not any(
                l <= (g["x0"] + g["x1"]) / 2 <= r and t <= (g["top"] + g["bottom"]) / 2 <= b
                for l, t, r, b in boxes
            )]

        flags = (pdf.TEXTFLAGS_RAWDICT | pdf.TEXT_IGNORE_ACTUALTEXT) & ~pdf.TEXT_PRESERVE_IMAGES
        full = outside_tables(flags & ~pdf.TEXT_CLIP)
        visible = outside_tables(flags | pdf.TEXT_CLIP)
        before, after = _identity(full), _identity(visible)
        removed = before - after
        if (not after or not after < before or removed.total() != 1
                or _compact(extract_text(full)) != _compact(text)):
            return body, None
        (origin, value), = removed
        if (len(value) != 1 or not value.isalpha() or value.isnumeric() or before[origin, value] != 1
                or _identity(outside_tables((flags | pdf.TEXT_CLIP) & ~pdf.TEXT_IGNORE_ACTUALTEXT)) != after):
            return body, None
        matches = [c for c in body.chars if c["text"] == value and c["upright"]
                   and abs(c["matrix"][-2] - origin[0]) <= .1
                   and abs(page.height - c["matrix"][-1] - origin[1]) <= .1]
        if len(matches) != 1:
            return body, None
        char, = matches
        rect = pdf.Rect(char["x0"], char["top"], char["x1"], char["bottom"])
        if (min(rect.width, rect.height) < 2 or not source.rect.contains(rect)
                or any(rect.intersects(box) for box in boxes)):
            return body, None
        filtered = body.filter(lambda obj: obj is not char)
        retained = _compact(filtered.extract_text())
        original = _compact(text)
        offset = next((i for i, (a, b) in enumerate(zip(original, retained)) if a != b), len(retained))
        if (retained != _compact(extract_text(visible)) or original[offset:offset+1] != value
                or original[:offset] + original[offset+1:] != retained
                or any(c.isnumeric() or c == value for c in retained[max(0, offset-1):offset+1])):
            return body, None
        pix = source.get_pixmap(clip=rect, dpi=288, colorspace=pdf.csRGB, alpha=False)
        if min(pix.samples) != 255:
            return body, None
        image = page.to_image(resolution=288).original.convert("RGB")
        crop = image.crop(tuple(round(v * scale) for v, scale in zip(
            rect, (image.width / page.width, image.height / page.height) * 2
        )))
        if any(low != 255 for low, high in crop.getextrema()):
            return body, None
        return filtered, dict(status="clip_applied", bbox=list(rect), original=value,
                              independent_render=True, source_page=page.page_number)
    except Exception as exc:
        _LOGGER.debug("Native body clip unavailable (%s)", type(exc).__name__)
        return body, None
